# -*- coding: utf-8 -*-
"""In-band package picks fw_image*.bin and compares dotted versions."""
import os
import tempfile
import unittest

import logging

from unittest import mock

from flash_fw.inband_flash import (
    find_fw_image_bin,
    flashfw_inband_main,
    parse_fw_version,
    parse_release_stamp,
    pick_latest_svn_rel,
    prepare_inband_package,
    read_version_from_fw_bin,
    remote_fw_upload_name,
    resolve_old_archive,
    version_str,
)
from flash_fw.fw_image_select import _select_fw_images


class InbandFwImageTest(unittest.TestCase):
    def test_prefer_fw_image_over_all_image(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "all_image.bin"), "wb") as fh:
                fh.write(b"all")
            with open(os.path.join(root, "fw_image.bin"), "wb") as fh:
                fh.write(b"fw")
            with open(os.path.join(root, "fw_imagexxxx.bin"), "wb") as fh:
                fh.write(b"fwx")
            hit = find_fw_image_bin(root)
            self.assertTrue(hit.endswith("fw_image.bin"))

    def test_fw_image_suffix_and_nested(self):
        with tempfile.TemporaryDirectory() as root:
            nested = os.path.join(root, "pkg")
            os.makedirs(nested)
            with open(os.path.join(nested, "fw_image01.bin"), "wb") as fh:
                fh.write(b"x")
            hit = find_fw_image_bin(root)
            self.assertTrue(hit.endswith("fw_image01.bin"))

    def test_fw_bin_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "fw.bin"), "wb") as fh:
                fh.write(b"legacy")
            hit = find_fw_image_bin(root)
            self.assertTrue(hit.endswith("fw.bin"))

    def test_missing_raises(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "all_image.bin"), "wb") as fh:
                fh.write(b"all")
            with self.assertRaises(FileNotFoundError):
                find_fw_image_bin(root)

    def test_version_compare(self):
        self.assertEqual(parse_fw_version("yunduv.01.00.54.31.c1a83"), (1, 0, 54, 31))
        self.assertTrue(parse_fw_version("01.00.50.00") < parse_fw_version("01.00.54.31"))
        self.assertEqual(version_str((1, 0, 54, 31)), "01.00.54.31")

    def test_pick_latest_svn_by_date_stamp(self):
        log = logging.getLogger("inband-test")
        listed = [
            "fw/huazhi_yunduv_release_20260726_01.00.53.21.tar.gz",
            "fw/huazhi_yunduv_release_20261014.tar.gz",
            "fw/huazhi_yunduv_release_20260916.tar.gz",
        ]
        # Date beats a lone dotted version in an older-dated name.
        self.assertTrue(
            pick_latest_svn_rel(log, listed).endswith("20261014.tar.gz")
        )
        self.assertEqual(parse_release_stamp("huazhi_yunduv_release_20261014.tar.gz"), 20261014)

    def test_read_version_from_fw_image_header(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "fw_image.bin")
            banner = b"yunduv.01.00.53.21.c2389.260726\x00" + b"\x00" * 64
            with open(path, "wb") as fh:
                fh.write(banner)
                fh.write(b"\x00" * 0x1000)
            self.assertEqual(read_version_from_fw_bin(path), "01.00.53.21")

    def test_read_version_from_all_image_at_0x1000(self):
        # all_image = header + spl + fw_image; version offset stays 0x1000.
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "all_image.bin")
            with open(path, "wb") as fh:
                fh.write(b"\xff" * 0x1000)  # header/spl junk at start
                fh.write(b"yunduv.01.00.54.31.c9999.261001\x00")
            self.assertEqual(read_version_from_fw_bin(path), "01.00.54.31")

    def test_flashfw_check_reads_fw_image_at_offset_0(self):
        from flash_fw.flashfw_main import (
            _image_version_offset,
            _read_version_from_image_local,
        )

        self.assertEqual(_image_version_offset("/tmp/fw_image.bin"), 0)
        self.assertEqual(_image_version_offset("/tmp/all_image_sw0.bin"), 0x1000)
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "fw_image.bin")
            with open(path, "wb") as fh:
                fh.write(b"yunduv.01.00.53.21.c2389.260726\x00")
                fh.write(b" " * 0x1000)  # noise at all_image offset
            self.assertEqual(_read_version_from_image_local(path), "01.00.53.21")

    def test_prepare_inband_accepts_bare_bin(self):
        log = logging.getLogger("inband-bin")
        with tempfile.TemporaryDirectory() as root:
            src = os.path.join(root, "fw_image.bin")
            with open(src, "wb") as fh:
                fh.write(b"yunduv.01.00.72.01.c66106.261207\x00")
            run_dir = os.path.join(root, "run")
            os.makedirs(run_dir)
            fw, ver_s, ver = prepare_inband_package(
                log, src, run_dir=run_dir, label="new",
            )
            self.assertEqual(ver_s, "01.00.72.01")
            self.assertEqual(ver, (1, 0, 72, 1))
            self.assertTrue(os.path.isfile(fw))
            self.assertTrue(fw.endswith("fw_image.bin"))

    def test_old_archive_uses_previous_release_not_named_older_version(self):
        log = logging.getLogger("inband-old")
        listed = [
            "fw/huazhi_yunduv_release_20260726_01.00.53.21.tar.gz",
            "fw/huazhi_yunduv_release_20261014.tar.gz",
            "fw/huazhi_yunduv_release_20261013.tar.gz",
            "fw/huazhi_yunduv_release_20261004.tar.gz",
        ]
        versions = {
            "huazhi_yunduv_release_20261013.tar.gz": (1, 0, 53, 61),
            "huazhi_yunduv_release_20261004.tar.gz": (1, 0, 53, 51),
            "huazhi_yunduv_release_20260726_01.00.53.21.tar.gz": (1, 0, 53, 21),
        }
        probed = []

        def _export(_logger, rel, dest):
            probed.append(os.path.basename(rel))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(b"pkg")
            return dest

        def _prepare(_logger, archive_path, run_dir=None, label=None, release="release"):
            base = os.path.basename(archive_path)
            ver = versions[base]
            return archive_path, version_str(ver), ver

        with tempfile.TemporaryDirectory() as root:
            with mock.patch(
                "flash_fw.inband_flash.list_svn_archives", return_value=listed,
            ), mock.patch(
                "flash_fw.inband_flash._svn_export_archive", side_effect=_export,
            ), mock.patch(
                "flash_fw.inband_flash.prepare_inband_package", side_effect=_prepare,
            ):
                chosen = resolve_old_archive(
                    log,
                    new_ver=(1, 0, 53, 71),
                    new_archive="fw/huazhi_yunduv_release_20261014.tar.gz",
                    old_fw_tar=None,
                    platform="huazhi",
                    projectname="yunduv",
                    release="release",
                    run_dir=root,
                )
        self.assertTrue(chosen.endswith("huazhi_yunduv_release_20261013.tar.gz"))
        self.assertEqual(probed, ["huazhi_yunduv_release_20261013.tar.gz"])

    def test_old_archive_skips_previous_package_when_version_is_not_older(self):
        log = logging.getLogger("inband-old-skip")
        listed = [
            "fw/pkg_20261014.tar.gz",
            "fw/pkg_20261013.tar.gz",
            "fw/pkg_20261004.tar.gz",
        ]
        versions = {
            "pkg_20261013.tar.gz": (1, 0, 53, 71),
            "pkg_20261004.tar.gz": (1, 0, 53, 51),
        }

        def _export(_logger, rel, dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(b"pkg")
            return dest

        def _prepare(_logger, archive_path, run_dir=None, label=None, release="release"):
            ver = versions[os.path.basename(archive_path)]
            return archive_path, version_str(ver), ver

        with tempfile.TemporaryDirectory() as root:
            with mock.patch(
                "flash_fw.inband_flash.list_svn_archives", return_value=listed,
            ), mock.patch(
                "flash_fw.inband_flash._svn_export_archive", side_effect=_export,
            ), mock.patch(
                "flash_fw.inband_flash.prepare_inband_package", side_effect=_prepare,
            ):
                chosen = resolve_old_archive(
                    log,
                    new_ver=(1, 0, 53, 71),
                    new_archive="fw/pkg_20261014.tar.gz",
                    old_fw_tar=None,
                    platform="huazhi",
                    projectname="yunduv",
                    release="release",
                    run_dir=root,
                )
        self.assertTrue(chosen.endswith("pkg_20261004.tar.gz"))

    def test_remote_name_uses_basename_plus_md5(self):
        with tempfile.TemporaryDirectory() as root:
            a = os.path.join(root, "fw_image.bin")
            b = os.path.join(root, "other", "fw_image.bin")
            os.makedirs(os.path.dirname(b))
            with open(a, "wb") as fh:
                fh.write(b"content-a")
            with open(b, "wb") as fh:
                fh.write(b"content-b")
            na = remote_fw_upload_name(a)
            nb = remote_fw_upload_name(b)
            self.assertTrue(na.startswith("fw_image_"))
            self.assertTrue(na.endswith(".bin"))
            self.assertNotEqual(na, nb)  # same basename, different content
            self.assertEqual(remote_fw_upload_name(a), na)  # stable


class InbandFailureKeepsSceneTest(unittest.TestCase):
    def test_failed_round_does_not_flash_recover_new(self):
        rounds = []

        def fail_round(*args, **kwargs):
            rounds.append(kwargs.get("expect_ver"))
            raise RuntimeError("version check failed index=0 expect~=01.00.53.71")

        log = logging.getLogger("inband-keep-scene")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("flash_fw.flashfw_main.load_config"), \
                mock.patch("flash_fw.flashfw_main._fw_local_run_dir", return_value=("id", tmp)), \
                mock.patch(
                    "comm.config_loader.resolve_diagnostics_zip",
                    return_value=("diagnostics", os.path.join(tmp, "diag.zip")),
                ), \
                mock.patch(
                    "stress.reboottest.runner.prepare_host_support_files",
                    return_value="diagnostics",
                ), \
                mock.patch(
                    "stress.reboottest.remote_checks.resolve_diag_bin",
                    return_value="/home/diagnostics/diagnostics",
                ), \
                mock.patch(
                    "flash_fw.inband_flash.resolve_new_archive",
                    return_value=os.path.join(tmp, "new.tar.gz"),
                ), \
                mock.patch(
                    "flash_fw.inband_flash.prepare_inband_package",
                    return_value=(
                        os.path.join(tmp, "fw_image.bin"),
                        "01.00.53.71",
                        (1, 0, 53, 71),
                    ),
                ), \
                mock.patch(
                    "flash_fw.inband_flash._resolve_per_switch_bins",
                    return_value=(
                        os.path.join(tmp, "fw_image.bin"),
                        "01.00.53.71",
                        (1, 0, 53, 71),
                        {},
                    ),
                ), \
                mock.patch("flash_fw.inband_flash._switch_indices", return_value=([0], {0: 0})), \
                mock.patch(
                    "flash_fw.inband_flash.flash_inband_round",
                    side_effect=fail_round,
                ):
            ok = flashfw_inband_main(
                log, "192.168.10.220", "root", "x",
                mode="once", fw_tar=os.path.join(tmp, "new.tar.gz"),
            )
        self.assertFalse(ok)
        self.assertEqual(rounds, ["01.00.53.71"])


class SelectFwImagesTest(unittest.TestCase):
    def test_single_all_image_keeps_regardless_of_cfg_arg(self):
        log = logging.getLogger("cfg-select")
        # Unified multi-cfg package: one all_image.bin (name may contain multi-cfg).
        path = (
            "/tmp/V104_afevalue1-huazhi-single_usp-multi-cfg-01.00.67/"
            "all_image.bin"
        )
        out = _select_fw_images(log, [path], cfg="cfg2")
        self.assertEqual(out, [path])

    def test_multi_cfg_still_filters(self):
        log = logging.getLogger("cfg-select")
        imgs = [
            "/pkg/cfg0_board/all_image.bin",
            "/pkg/cfg1_board/all_image.bin",
        ]
        out = _select_fw_images(log, imgs, cfg="cfg1")
        self.assertEqual(out, [imgs[1]])

    def test_multi_cfg_missing_requested_cfg_fails(self):
        log = logging.getLogger("cfg-select")
        imgs = [
            "/pkg/cfg0_board/all_image.bin",
            "/pkg/cfg1_board/all_image.bin",
        ]
        with self.assertRaises(RuntimeError) as ctx:
            _select_fw_images(log, imgs, cfg="cfg2")
        self.assertIn("no image for cfg2", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
