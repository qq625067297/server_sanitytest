#!/usr/bin/env python3
"""wait_host_down: fast reboot must not reset dead streak on SSH-back."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stress.reboottest import remote_checks
from stress.reboottest.result_model import IterationFailure


class WaitHostDownTest(unittest.TestCase):
    def setUp(self):
        self.log = mock.Mock()

    def test_ssh_back_after_down_counts_as_proven(self):
        # Sequence: SSH fail+ping fail, SSH fail+ping fail, SSH up → return
        ssh_rcs = [255, 255, 0]
        ping_oks = [False, False]

        def _remote(*_a, **_k):
            return ssh_rcs.pop(0)

        def _callcmd(*_a, **_k):
            return (ping_oks.pop(0), "")

        with mock.patch.object(remote_checks, "remotecmd", side_effect=_remote), \
             mock.patch.object(remote_checks, "callcmd", side_effect=_callcmd), \
             mock.patch.object(remote_checks.time, "sleep", return_value=None):
            remote_checks.wait_host_down(
                self.log, "192.0.2.1", "u", "p",
                timeout=30, consecutive=3, poll_interval=0,
            )

    def test_never_down_raises(self):
        with mock.patch.object(remote_checks, "remotecmd", return_value=0), \
             mock.patch.object(remote_checks.time, "sleep", return_value=None), \
             mock.patch.object(remote_checks.time, "time", side_effect=[0, 0, 200]):
            with self.assertRaises(IterationFailure) as ctx:
                remote_checks.wait_host_down(
                    self.log, "192.0.2.1", "u", "p",
                    timeout=120, consecutive=3, poll_interval=0,
                )
            self.assertEqual(ctx.exception.code, "reboot_not_occurred")

    def test_sustained_down_still_works(self):
        with mock.patch.object(remote_checks, "remotecmd", return_value=255), \
             mock.patch.object(remote_checks, "callcmd", return_value=(False, "")), \
             mock.patch.object(remote_checks.time, "sleep", return_value=None):
            remote_checks.wait_host_down(
                self.log, "192.0.2.1", "u", "p",
                timeout=30, consecutive=2, poll_interval=0,
            )


if __name__ == "__main__":
    unittest.main()
