#!/usr/bin/env python3
"""gpu_perf tools.json: short names stay short; resolve fills abs at runtime."""
import json
import os
import subprocess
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

    def test_load_tools_from_suite_directory(self):
        """Starting inside gpu_perf/ must still import the project comm package."""
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        script = (
            "import tool_discovery as t\n"
            "cfg, _path = t.load_tools('tools.json')\n"
            "import comm\n"
            "print(cfg['nccl_home'])\n"
            "print(comm.__file__)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.path.join(ROOT, "gpu_perf"),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[0], "nccl_home")
        self.assertEqual(
            os.path.realpath(lines[1]),
            os.path.realpath(os.path.join(ROOT, "comm", "__init__.py")),
        )

    def test_load_tools_from_flat_dut_directory(self):
        """Uploaded layout keeps comm beside the suite files."""
        import shutil

        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as td:
            shutil.copy2(os.path.join(ROOT, "gpu_perf", "tool_discovery.py"), td)
            shutil.copy2(os.path.join(ROOT, "gpu_perf", "tools.json"), td)
            os.makedirs(os.path.join(td, "comm"))
            shutil.copy2(os.path.join(ROOT, "comm", "__init__.py"), os.path.join(td, "comm"))
            shutil.copy2(
                os.path.join(ROOT, "comm", "crosslink_fun.py"),
                os.path.join(td, "comm"),
            )
            script = (
                "import tool_discovery as t\n"
                "cfg, _path = t.load_tools('tools.json')\n"
                "import comm\n"
                "print('crosslink=' + cfg['crosslink_json'])\n"
                "print(comm.__file__)\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=td,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(lines[0], "crosslink=")
            self.assertEqual(
                os.path.realpath(lines[1]),
                os.path.realpath(os.path.join(td, "comm", "__init__.py")),
            )

    def test_omitted_crosslink_defaults_to_auto(self):
        import argparse
        from unittest import mock

        import run_gpu_perf as gp
        from gpu_perf.remote_runner import build_argv

        self.assertEqual(
            build_argv(quick=True),
            ["--quick", "--crosslink", "auto"],
        )
        self.assertEqual(
            build_argv(crosslink="0 20 0 1 4 0"),
            ["--crosslink", "0 20 0 1 4 0"],
        )
        self.assertEqual(build_argv(no_fabric=True), ["--no-fabric"])

        runner = gp.Runner.__new__(gp.Runner)
        runner.args = argparse.Namespace(crosslink="")
        runner.cfg = {"crosslink_json": ""}
        runner.diag = "/tmp/diag"
        with mock.patch(
            "comm.crosslink_fun.resolve_auto_cs_set_six_local",
            return_value=["0", "20", "0", "1", "4", "0"],
        ) as auto_fn:
            spec, explicit = runner.crosslink_file()
        self.assertEqual(spec, ["0", "20", "0", "1", "4", "0"])
        self.assertTrue(explicit)
        auto_fn.assert_called_once()

        runner.args = argparse.Namespace(crosslink="/tmp/crosslink.json")
        spec, explicit = runner.crosslink_file()
        self.assertEqual(spec, "/tmp/crosslink.json")
        self.assertTrue(explicit)


if __name__ == "__main__":
    unittest.main()
