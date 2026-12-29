#!/usr/bin/env python3
"""This-run lt_stress log pull failure must not leave a PASS."""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lt_stress import remote_runner as rr  # noqa: E402


class LtStressPullTest(unittest.TestCase):
    def test_mocked_pull_failure_sets_rc_at_least_one(self):
        evidence = []
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(rr, "_ssh_base", return_value=["ssh"]), \
                    mock.patch.object(rr, "control_command"), \
                    mock.patch.object(rr, "_upload_suites"), \
                    mock.patch.object(rr, "_upload_shared"), \
                    mock.patch.object(
                        rr, "_prepare_remote_crosslink_argv",
                        side_effect=lambda host, user, password, remote_dir, extra_argv, logger=None: extra_argv,
                    ), \
                    mock.patch.object(rr, "_upload_workflow_switchinfo"), \
                    mock.patch.object(rr, "_probe_diag_home", return_value=""), \
                    mock.patch.object(rr, "_run_one_remote", return_value=0), \
                    mock.patch.object(rr, "_pull_suite_session_logs", return_value=None):
                results = rr.run_remote_many(
                    mock.Mock(), "192.0.2.10", "root", "x", ["lt_loop"],
                    pull_to=tmp, evidence=evidence,
                )
        self.assertEqual(results, [("lt_loop", 1)])
        self.assertEqual(evidence[0]["rc"], 1)
        self.assertEqual(evidence[0]["companion_dir"], "")

    def test_pass_rc_fails_when_this_run_result_failed(self):
        evidence = []
        with tempfile.TemporaryDirectory() as tmp:
            session = os.path.join(tmp, "lt_loop_session")
            os.makedirs(session)
            with open(os.path.join(session, "RESULT.txt"), "w", encoding="utf-8") as fh:
                fh.write("FAIL\n")
            with mock.patch.object(rr, "_ssh_base", return_value=["ssh"]), \
                    mock.patch.object(rr, "control_command"), \
                    mock.patch.object(rr, "_upload_suites"), \
                    mock.patch.object(rr, "_upload_shared"), \
                    mock.patch.object(
                        rr, "_prepare_remote_crosslink_argv",
                        side_effect=lambda host, user, password, remote_dir, extra_argv, logger=None: extra_argv,
                    ), \
                    mock.patch.object(rr, "_upload_workflow_switchinfo"), \
                    mock.patch.object(rr, "_probe_diag_home", return_value=""), \
                    mock.patch.object(rr, "_run_one_remote", return_value=0), \
                    mock.patch.object(rr, "_pull_suite_session_logs", return_value=session):
                results = rr.run_remote_many(
                    mock.Mock(), "192.0.2.10", "root", "x", ["lt_loop"],
                    pull_to=tmp, evidence=evidence,
                )
        self.assertEqual(results, [("lt_loop", 1)])

    def test_local_zero_rc_fails_when_this_run_result_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake_bounded(cmd, timeout, cwd=None, env=None, check=False):
                root = cmd[cmd.index("--log-dir") + 1]
                os.makedirs(root, exist_ok=True)
                with open(os.path.join(root, "RESULT.txt"), "w", encoding="utf-8") as fh:
                    fh.write("FAIL\n")
                return 0

            with mock.patch("comm.proc_timeout.run_bounded", side_effect=fake_bounded):
                rc = rr.run_local("lt_loop", log_dir=tmp)
            self.assertEqual(rc, 1)
            self.assertTrue(any(name.startswith("lt_loop_") for name in os.listdir(tmp)))

    def test_local_skip_result_keeps_zero_rc(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake_bounded(cmd, timeout, cwd=None, env=None, check=False):
                root = cmd[cmd.index("--log-dir") + 1]
                os.makedirs(root, exist_ok=True)
                with open(os.path.join(root, "RESULT.txt"), "w", encoding="utf-8") as fh:
                    fh.write("SKIP\n")
                return 0

            with mock.patch("comm.proc_timeout.run_bounded", side_effect=fake_bounded):
                rc = rr.run_local("lt_loop", log_dir=tmp)
            self.assertEqual(rc, 0)

    def test_skip_result_keeps_zero_rc(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "RESULT.txt"), "w", encoding="utf-8") as fh:
                fh.write("SKIP\n")
            self.assertFalse(rr.suite_result_failed(tmp))
            with open(os.path.join(tmp, "RESULT.txt"), "w", encoding="utf-8") as fh:
                fh.write("PASS\n")
            self.assertFalse(rr.suite_result_failed(tmp))

    def test_require_missing_evidence_stays_error(self):
        from lt_stress.cli_entry import _write_companion_index

        with tempfile.TemporaryDirectory() as tmp:
            rows = _write_companion_index(tmp, "require", [{
                "suite": "multi_stress", "rc": 1,
                "companion_dir": "",
            }])
        self.assertEqual(rows[0]["status"], "ERROR")
        self.assertEqual(rows[0]["rc"], 2)
        self.assertIn("验收证据不足", rows[0]["stop_reason"])
