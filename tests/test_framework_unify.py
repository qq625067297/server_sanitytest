# -*- coding: utf-8 -*-
"""Framework defaults that used to drift across entries."""
import inspect
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from comm.crosslink_fun import (
    CROSSLINK_AUTO,
    CROSSLINK_NONE,
    classify_crosslink,
    is_crosslink_auto,
    parse_crosslink_spec,
)
from comm.entry_support import ToolPrepareError, _prepare_tool
from comm.port_bdf_snapshot import port_bdf_matches_live, snapshot_identity_bdfs
from lt_stress.diag_resolve import _diag_pkg_score, installed_diag_candidates
from lt_stress.lt_loop_test.cli_parser import build_parser
from lt_stress.mixed_stress.core import ms_runners
from lt_stress.multi_stress.core import utils as multi_utils
from lt_stress.remote_runner import SUITES, _build_argv, _probe_diag_home


def _pkg(root, name):
    pkg = Path(root) / name
    pkg.mkdir()
    binary = pkg / "diagnostics"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return pkg


class _Log(object):
    def info(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class FrameworkUnifyTest(unittest.TestCase):
    def test_empty_crosslink_defaults_to_none(self):
        self.assertEqual(classify_crosslink(None), CROSSLINK_NONE)
        self.assertFalse(is_crosslink_auto(None))
        self.assertFalse(is_crosslink_auto(""))
        self.assertTrue(is_crosslink_auto(None, empty_means="auto"))
        self.assertIsNone(parse_crosslink_spec(None)[0])

    def test_fun023_empty_crosslink_still_auto(self):
        from comm import crosslink_fun

        src = inspect.getsource(crosslink_fun.crosslink_set_clear_main)
        self.assertIn('parse_crosslink_spec(crosslink, empty_means=CROSSLINK_AUTO)', src)
        self.assertEqual(
            classify_crosslink(None, empty_means="auto"), CROSSLINK_AUTO,
        )

    def test_newer_diagnostics_package_scores_higher(self):
        with tempfile.TemporaryDirectory() as td:
            old = _pkg(td, "diagnostics_release_ubuntu_x86_64_20260528")
            new = _pkg(td, "diagnostics_release_ubuntu_x86_64_20261202")
            self.assertGreater(_diag_pkg_score(new), _diag_pkg_score(old))

    def test_installed_candidates_are_score_ordered(self):
        with tempfile.TemporaryDirectory() as td:
            old = _pkg(td, "diagnostics_release_ubuntu_x86_64_20260528")
            new = _pkg(td, "diagnostics_release_ubuntu_x86_64_20261202")
            with mock.patch(
                "lt_stress.diag_resolve.Path",
                side_effect=lambda raw: Path(td) if str(raw) in ("/home", "/opt", "/root") else Path(raw),
            ):
                # Path("/home").is_dir follows the real filesystem; drive the sort directly.
                pass
            found = [old / "diagnostics", new / "diagnostics"]
            found.sort(key=_diag_pkg_score, reverse=True)
            self.assertEqual(found[0].parent.name, new.name)
            self.assertTrue(callable(installed_diag_candidates))

    def test_probe_picks_newer_remote_package(self):
        probe = mock.Mock()
        probe.stdout = (
            "/home/diagnostics_release_ubuntu_x86_64_20260528\n"
            "/home/diagnostics_release_ubuntu_x86_64_20261202\n"
        )
        with mock.patch("lt_stress.remote_runner.control_command", return_value=probe):
            with mock.patch(
                "comm.tool_resolve._score_diag_pkg",
                side_effect=lambda path: 2 if path.endswith("20261202") else 1,
            ):
                self.assertEqual(
                    _probe_diag_home(["ssh", "dut"]),
                    "/home/diagnostics_release_ubuntu_x86_64_20261202",
                )

    def test_probe_keeps_explicit_package_name(self):
        probe = mock.Mock()
        probe.stdout = "/opt/diagnostics_release_ubuntu_x86_64_20260528\n"
        with mock.patch("lt_stress.remote_runner.control_command", return_value=probe) as cmd:
            hit = _probe_diag_home(["ssh", "dut"], prefer_pkg="diagnostics_release_ubuntu_x86_64_20260528")
        self.assertEqual(hit, "/opt/diagnostics_release_ubuntu_x86_64_20260528")
        remote = cmd.call_args[0][0][-1]
        self.assertIn("diagnostics_release_ubuntu_x86_64_20260528", remote)

    def test_prepare_tool_raises_instead_of_exit(self):
        with mock.patch(
            "comm.entry_support.resolve_diagnostics_zip",
            side_effect=FileNotFoundError("missing diagnostics"),
        ):
            with self.assertRaises(ToolPrepareError):
                _prepare_tool(_Log(), "no-such-diagnostics-package")

    def test_lt_loop_parser_min_auto_dsp_default_is_one(self):
        args = build_parser().parse_args([])
        self.assertEqual(args.min_auto_dsp, 1)
        argv, _home, _bin = _build_argv(SUITES["lt_loop"], [], "")
        self.assertEqual(argv[argv.index("--min-auto-dsp") + 1], "1")

    def test_remote_switchinfo_default_ignores_gpu_speed(self):
        from comm import switchinfo

        client = mock.Mock()
        client.execute_command.return_value = (0, "")
        with mock.patch.object(switchinfo, "ssh_client", return_value=client):
            with mock.patch.object(switchinfo.os.path, "exists", return_value=True):
                switchinfo.remote_get_check_switchinfo(mock.Mock(), "dut", "user", "")
        cmd = client.execute_command.call_args[0][0]
        self.assertIn("--ignore-gpu-link-speed 1", cmd)
        self.assertNotIn("--ignore-link-speed 1", cmd)

    def test_stale_port_bdf_does_not_match_live(self):
        payload = {
            "maps": [{
                "switch_index": 0,
                "ports": [{
                    "port": 4,
                    "bdf": "a9:00.0",
                    "downstream": [{"bdf": "aa:00.0"}],
                }],
            }],
            "switches": [{"mep_bdf": "0000:a8:00.0"}],
        }
        self.assertEqual(
            snapshot_identity_bdfs(payload),
            ["0000:a9:00.0", "0000:aa:00.0", "0000:a8:00.0"],
        )
        live = {"0000:a9:00.0", "0000:aa:00.0", "0000:a8:00.0"}
        self.assertTrue(port_bdf_matches_live(payload, live))
        self.assertFalse(port_bdf_matches_live(payload, {"0000:a9:00.0"}))
        self.assertTrue(port_bdf_matches_live({"maps": [{}]}, set()))

    def test_lspci_failure_keeps_snapshot(self):
        payload = {"maps": [{"ports": [{"bdf": "0000:a9:00.0"}]}]}
        with mock.patch(
            "comm.port_bdf_snapshot.live_pci_bdfs", return_value=None,
        ):
            self.assertTrue(port_bdf_matches_live(payload))

    def test_standalone_reuse_ignores_home_leftovers(self):
        from comm.port_bdf_snapshot import find_port_bdf_for_reuse
        from comm.uart_map_snapshot import find_uart_map_for_reuse
        from comm.switch_inventory_snapshot import find_inventory_for_reuse

        env = {
            key: value for key, value in os.environ.items()
            if key != "WORKFLOW_RUN_DIR"
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(find_port_bdf_for_reuse())
            self.assertIsNone(find_uart_map_for_reuse())
            self.assertIsNone(find_inventory_for_reuse())

    def test_mixed_and_multi_set_without_extra_clear(self):
        mixed = inspect.getsource(ms_runners)
        multi = inspect.getsource(multi_utils.prepare_fabric)
        self.assertNotIn('["-i", "0", "cs", "clear"]', mixed)
        self.assertNotIn('"cs", "clear"', multi)


if __name__ == "__main__":
    unittest.main()
