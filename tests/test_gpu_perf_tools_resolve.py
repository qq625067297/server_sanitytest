#!/usr/bin/env python3
"""gpu_perf tools.json: short names stay short; resolve fills abs at runtime."""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "gpu_perf"))


class GpuPerfToolsResolveTest(unittest.TestCase):
    def test_load_tools_keeps_short_names(self):
        import run_gpu_perf as gp

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tools.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "nccl_home": "nccl_home",
                        "nvbandwidth": "nvbandwidth",
                        "p2p_test": "p2pBandwidthLatencyTest",
                        "diag_home": "diagnostics",
                        "crosslink_json": "auto",
                    },
                    fh,
                )
            cfg, loaded = gp.load_tools(path)
            self.assertEqual(loaded, os.path.abspath(path))
            self.assertEqual(cfg["nvbandwidth"], "nvbandwidth")
            self.assertEqual(cfg["p2p_test"], "p2pBandwidthLatencyTest")
            self.assertEqual(cfg["nccl_home"], "nccl_home")
            self.assertEqual(cfg["diag_home"], "diagnostics")
            self.assertEqual(cfg["crosslink_json"], "auto")
            # Must not have been joined onto the config directory
            self.assertFalse(cfg["nvbandwidth"].startswith(td))

    def test_load_tools_joins_relative_paths_only(self):
        import run_gpu_perf as gp

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tools.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"nvbandwidth": "bin/nvbandwidth"}, fh)
            cfg, _ = gp.load_tools(path)
            self.assertEqual(
                cfg["nvbandwidth"],
                os.path.normpath(os.path.join(td, "bin/nvbandwidth")),
            )

    def test_resolve_tools_writes_short_name_for_empty_key(self):
        import run_gpu_perf as gp

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tools.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"nvbandwidth": ""}, fh)

            fake = os.path.join(td, "nvbandwidth")
            with open(fake, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\n")
            os.chmod(fake, 0o755)

            # resolve_tools 与 _expand_tool_name/search_nvb 同模块解析名字；
            # 抽出到 tool_discovery 后须在该模块上打桩（run_gpu_perf 仅再导出）。
            owner = sys.modules[gp.resolve_tools.__module__]
            orig_expand = owner._expand_tool_name
            orig_search = owner.search_nvb

            def _expand(configured, prefer="path"):
                if configured in ("nvbandwidth", fake):
                    return fake
                return orig_expand(configured, prefer=prefer)

            owner._expand_tool_name = _expand
            owner.search_nvb = lambda: (None, [])
            try:
                cfg, out_path, written, amb = gp.resolve_tools(
                    {"nvbandwidth": ""}, path,
                )
            finally:
                owner._expand_tool_name = orig_expand
                owner.search_nvb = orig_search

            self.assertEqual(cfg["nvbandwidth"], fake)
            self.assertIn("nvbandwidth", written)
            with open(out_path, encoding="utf-8") as fh:
                saved = json.load(fh)
            # File keeps portable short name, not absolute path
            self.assertEqual(saved["nvbandwidth"], "nvbandwidth")
            self.assertEqual(amb, [])


if __name__ == "__main__":
    unittest.main()
