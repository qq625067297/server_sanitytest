#!/usr/bin/env python3
"""--script path repair keeps arguments. No DUT."""
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.tool_resolve import join_cmd_tokens, resolve_cmd_line, split_cmd_prog


class ScriptResolveTest(unittest.TestCase):
    def test_split_skips_env_and_keeps_args(self):
        tokens, idx = split_cmd_prog("FOO=1 /old/path/iperf3 -c 10.0.0.2 -t 30")
        self.assertTrue(tokens[idx].endswith("iperf3"))
        self.assertEqual(tokens[idx + 1:], ["-c", "10.0.0.2", "-t", "30"])

    def test_broken_path_rewritten_args_kept(self):
        which = shutil.which("bash")
        self.assertTrue(which)
        base = os.path.basename(which)
        fixed = resolve_cmd_line("/no/such/dir/%s -lc 'echo hi'" % base)
        self.assertTrue(fixed.startswith("/"))
        self.assertNotIn("/no/such/dir/", fixed)
        self.assertIn("-lc", fixed)
        self.assertIn("echo hi", fixed)
        tokens, idx = split_cmd_prog(fixed)
        self.assertEqual(tokens[idx], which)
        self.assertEqual(tokens[idx + 1:], ["-lc", "echo hi"])

    def test_remote_probe_rewrites_missing_path(self):
        from stress.reboottest import preflight

        seen = {}

        def _missing(*_a, **_k):
            return False

        def _search(*_a, **_k):
            seen["searched"] = True
            return "/usr/bin/iperf3", ["/usr/bin/iperf3"]

        orig_exec = preflight._remote_test_executable
        orig_search = preflight._remote_search_basename
        preflight._remote_test_executable = _missing
        preflight._remote_search_basename = _search
        try:
            out = preflight.resolve_and_probe_remote_script(
                None, "h", "u", "p",
                "/wrong/iperf3 -c 10.0.0.2 -t 30",
            )
        finally:
            preflight._remote_test_executable = orig_exec
            preflight._remote_search_basename = orig_search

        self.assertTrue(seen.get("searched"))
        tokens, idx = split_cmd_prog(out)
        self.assertEqual(tokens[idx], "/usr/bin/iperf3")
        self.assertEqual(tokens[idx + 1:], ["-c", "10.0.0.2", "-t", "30"])
        self.assertEqual(join_cmd_tokens(tokens), out)

    def test_remote_probe_keeps_existing_path(self):
        from stress.reboottest import preflight

        def _ok(*_a, **_k):
            return True

        orig = preflight._remote_test_executable
        preflight._remote_test_executable = _ok
        try:
            raw = "/usr/bin/iperf3 -c 10.0.0.2 -t 30"
            out = preflight.resolve_and_probe_remote_script(None, "h", "u", "p", raw)
        finally:
            preflight._remote_test_executable = orig
        self.assertEqual(out, raw)

    def test_p2p_catalog_includes_non_build_and_rejects_unexpanded_glob(self):
        from comm.tool_resolve import globs_for_basename, pick_exec_candidate

        globs = globs_for_basename("p2pBandwidthLatencyTest")
        self.assertTrue(
            any("/Samples/" in g and "/build/" not in g for g in globs),
            globs,
        )
        self.assertTrue(
            any(g.startswith("/cuda-samples-") for g in globs),
            globs,
        )
        real = (
            "/opt/cuda-samples-13.0/Samples/5_Domain_Specific/"
            "p2pBandwidthLatencyTest/p2pBandwidthLatencyTest"
        )
        fake = (
            "/opt/cuda-samples-*/build/Samples/5_Domain_Specific/"
            "p2pBandwidthLatencyTest/p2pBandwidthLatencyTest"
        )
        best, _ = pick_exec_candidate([fake, real], remote=True)
        self.assertEqual(best, real)

    def test_remote_find_covers_fs_root_extra_dirs(self):
        from stress.reboottest import preflight
        import inspect

        src = inspect.getsource(preflight._remote_search_basename)
        self.assertIn("for d in /*", src)
        self.assertIn("/$base", src)
        # find is primary; layout globs only when find empty
        self.assertIn("layout-agnostic", src)
        self.assertIn("_remote_test_executable", src)

    def test_nccl_and_nvbandwidth_globs_cover_root_and_non_build(self):
        from comm.tool_resolve import globs_for_basename, pick_exec_candidate

        nccl = globs_for_basename("all_reduce_perf")
        self.assertTrue(any(g.startswith("/nccl-tests") for g in nccl), nccl)
        self.assertTrue(
            any("/nccl-tests*/all_reduce_perf" in g or g.endswith("/nccl-tests*/all_reduce_perf") for g in nccl),
            nccl,
        )
        self.assertTrue(any("/build/all_reduce_perf" in g for g in nccl), nccl)

        nvb = globs_for_basename("nvbandwidth")
        self.assertTrue(any(g.startswith("/nvbandwidth") for g in nvb), nvb)
        self.assertTrue(any(g.endswith("/nvbandwidth*/nvbandwidth") or "/nvbandwidth*/nvbandwidth" == g for g in nvb), nvb)

        real = "/nccl-tests/build/all_reduce_perf"
        fake = "/opt/nccl-tests*/build/all_reduce_perf"
        best, _ = pick_exec_candidate([fake, real], remote=True)
        self.assertEqual(best, real)


if __name__ == "__main__":
    unittest.main()
