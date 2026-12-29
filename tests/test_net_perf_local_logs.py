# -*- coding: utf-8 -*-
"""Local net_perf must copy only this-run logs into the entry pull_to dir."""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class NetPerfLocalLogsTest(unittest.TestCase):
    def test_run_local_copies_this_run_dir_and_ignores_stale(self):
        from net_perf import remote_runner as net

        with tempfile.TemporaryDirectory() as tmp:
            pkg = os.path.join(tmp, "pkg")
            pull_to = os.path.join(tmp, "pull")
            os.makedirs(os.path.join(pkg, "logs", "net_old"))
            with open(os.path.join(pkg, "logs", "net_old", "summary.json"), "w", encoding="utf-8") as fh:
                json.dump({"pass": True, "stale": True}, fh)
            os.makedirs(pull_to)

            def fake_run(cmd, cwd=None, env=None, check=False, timeout=None):
                run_id = (env or {}).get("RUN_ID")
                rundir = os.path.join(pkg, "logs", run_id)
                os.makedirs(rundir, exist_ok=True)
                with open(os.path.join(rundir, "summary.json"), "w", encoding="utf-8") as fh:
                    json.dump({"pass": True, "this_run": True}, fh)

                class Proc:
                    returncode = 0

                return Proc()

            with patch.object(net, "HERE", pkg), \
                 patch.object(net, "_run_stamp", return_value="20261226180000"), \
                 patch("comm.proc_timeout.subprocess.run", side_effect=fake_run):
                rc = net.run_local(["net", "--duration", "1"], pull_to=pull_to)

            self.assertEqual(rc, 0)
            copied = os.path.join(pull_to, "net_20261226180000", "summary.json")
            self.assertTrue(os.path.isfile(copied))
            with open(copied, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertTrue(data.get("this_run"))
            self.assertFalse(os.path.exists(os.path.join(pull_to, "net_old")))
            self.assertTrue(os.path.isfile(os.path.join(pkg, "logs", "net_old", "summary.json")))

    def test_prerequisite_line_is_kept_for_result(self):
        from net_perf import remote_runner as net

        self.assertEqual(
            net.prerequisite_from_dut_lines(["noise", "没有 iperf3，无法测试带宽"]),
            "没有 iperf3，无法测试带宽",
        )
        self.assertEqual(
            net.prerequisite_from_dut_lines(["[dut] 没有可测试的端口对"]),
            "没有可测试的端口对",
        )
        self.assertEqual(net.prerequisite_from_dut_lines(["ordinary failure"]), "")


if __name__ == "__main__":
    unittest.main()
