# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from comm.cpu_governor import boost, restore
from unittest import mock

from comm.ensure_deps import (
    PIP_INDEX_URL,
    ensure_packages,
    ensure_controller_deps,
    ensure_bins,
    install_python_package,
    pip_install_argv,
    reset_outbound_cache,
)
from comm.remote_deploy import rewrite_crosslink_argv


class EnsureDepsTest(unittest.TestCase):
    def test_already_present(self):
        # stdlib module as "required" via a real third-party we know exists in CI/controller
        # Use json as import name only through ensure path for optional empty
        warns = ensure_packages(required=(), optional=(), try_install=False)
        self.assertEqual(warns, [])

    def test_optional_missing_warns(self):
        warns = ensure_packages(
            required=(),
            optional=(("definitely_not_a_real_pkg_xyz", "definitely-not-a-real-pkg-xyz"),),
            try_install=False,
        )
        self.assertEqual(len(warns), 1)

    def test_skip_env(self):
        old = os.environ.get("SANITY_SKIP_DEPS")
        os.environ["SANITY_SKIP_DEPS"] = "1"
        try:
            self.assertEqual(ensure_controller_deps(try_install=False), [])
        finally:
            if old is None:
                os.environ.pop("SANITY_SKIP_DEPS", None)
            else:
                os.environ["SANITY_SKIP_DEPS"] = old

    def test_ensure_bins_required_missing(self):
        with self.assertRaises(RuntimeError):
            ensure_bins(required=["definitely_not_a_bin_xyz_999"], optional=(), log=None)

    def test_ensure_bins_optional_missing(self):
        warns = ensure_bins(
            required=(),
            optional=["definitely_not_a_bin_xyz_999"],
            log=None,
        )
        self.assertEqual(len(warns), 1)

    def test_ensure_bins_ping_ok(self):
        self.assertEqual(ensure_bins(required=["ping"], optional=(), log=None), [])

    def test_pip_uses_tuna_index(self):
        argv = pip_install_argv("paramiko")
        self.assertIn("-i", argv)
        self.assertIn(PIP_INDEX_URL, argv)
        self.assertEqual(PIP_INDEX_URL, "https://pypi.tuna.tsinghua.edu.cn/simple")

    def test_offline_skips_pip_and_apt(self):
        reset_outbound_cache()
        with mock.patch("comm.ensure_deps.outbound_network_ok", return_value=False):
            with mock.patch("comm.ensure_deps._run_install") as run_install:
                with mock.patch("comm.ensure_deps._apt_install") as apt_install:
                    ok, err = install_python_package("paramiko")
        self.assertFalse(ok)
        self.assertIn("www.baidu.com", err)
        run_install.assert_not_called()
        apt_install.assert_not_called()

    def test_pip_failure_falls_back_to_apt(self):
        reset_outbound_cache()
        with mock.patch("comm.ensure_deps.outbound_network_ok", return_value=True):
            with mock.patch(
                "comm.ensure_deps._run_install",
                return_value=(False, "error: externally-managed-environment"),
            ):
                with mock.patch(
                    "comm.ensure_deps._apt_install", return_value=(True, ""),
                ) as apt_install:
                    ok, err = install_python_package("paramiko")
        self.assertTrue(ok)
        self.assertEqual(err, "")
        apt_install.assert_called_once()


class CpuGovernorTest(unittest.TestCase):
    def test_boost_restore_no_raise(self):
        saved = boost()
        restore(saved)
        restore([])
        restore(None)


class RemoteDeployTest(unittest.TestCase):
    def test_rewrite_local_json(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{}")
            argv, upload = rewrite_crosslink_argv(
                ["--crosslink", path, "--x", "1"], "/r/crosslink.json",
            )
            self.assertEqual(argv[1], "/r/crosslink.json")
            self.assertEqual(upload, os.path.abspath(path))
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
