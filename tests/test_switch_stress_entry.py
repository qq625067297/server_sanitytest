# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.entry_registry import lookup
from switch_stress.remote_runner import build_argv, load_result, result_path_in


class SwitchStressEntryTest(unittest.TestCase):
    def test_format_case_list(self):
        from switch_stress.run_suite import format_case_list
        text = "\n".join(format_case_list())
        self.assertIn("TC-P0-01", text)
        self.assertIn("TC-P0-06", text)
        self.assertIn("TC-P2-02", text)
        self.assertIn("默认", text)

    def test_registry(self):
        self.assertEqual(lookup("switch_stress")[0], "switch_stress_main")
        self.assertEqual(lookup("fabric_stress")[0], "switch_stress_main")

    def test_auto_without_diag_raises_value_error(self):
        from switch_stress.suite_parse import parse_crosslink_arg
        with self.assertRaises(ValueError) as ctx:
            parse_crosslink_arg("auto", diag="/nonexistent/diagnostics")
        self.assertIn("auto", str(ctx.exception).lower())

    def test_build_argv(self):
        argv = build_argv(
            priority="P0", stress=60, no_fabric=True, diag="/home/x/diagnostics",
            log_dir="/tmp/suite_20261204120000",
        )
        self.assertIn("--priority", argv)
        self.assertIn("P0", argv)
        self.assertIn("--no-fabric", argv)
        self.assertIn("--diag", argv)
        self.assertIn("--log-dir", argv)
        self.assertIn("/tmp/suite_20261204120000", argv)
        argv2 = build_argv(case="TC-P0-08", crosslink="0 1 0 1 4 0")
        self.assertIn("--case", argv2)
        self.assertIn("--crosslink", argv2)
        self.assertNotIn("--priority", argv2)

    def test_result_path_in_no_mtime(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(result_path_in(root))
            path = os.path.join(root, "RESULT.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("PASS\n")
            self.assertEqual(result_path_in(root), path)

    def test_load_result(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "RESULT.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("FAIL\nfail=1\n")
            with open(os.path.join(root, "summary.tsv"), "w", encoding="utf-8") as fh:
                fh.write("id\tpriority\tstatus\tdetail\n")
                fh.write("TC-P0-01\tP0\tFAIL\tbad\n")
            ok, fails = load_result(path)
            self.assertFalse(ok)
            self.assertTrue(any("TC-P0-01" in x for x in fails))

    def test_pass_result_fails_when_summary_has_fail(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "RESULT.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("PASS\n")
            with open(os.path.join(root, "summary.tsv"), "w", encoding="utf-8") as fh:
                fh.write("id\tpriority\tstatus\tdetail\n")
                fh.write("TC-P0-01\tP0\tFAIL\tbad\n")
            ok, fails = load_result(path)
            self.assertFalse(ok)
            self.assertTrue(any("TC-P0-01" in x for x in fails))

    def test_empty_case_selection_is_not_a_pass(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "switch_stress", "run_suite.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("没有选中任何用例，不能判定通过", text)


if __name__ == "__main__":
    unittest.main()
