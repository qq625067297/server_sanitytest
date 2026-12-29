# -*- coding: utf-8 -*-
"""Release firmware archives are checked against their own md5.txt."""
import hashlib
import logging
import os
import tempfile
import unittest

from flash_fw.flashfw_main import (
    infer_release_from_filename,
    md5_required_for_release,
    parse_md5_manifest,
    release_for_local_archive,
    resolve_user_flash_release,
    verify_fw_md5,
)


def _md5(data):
    return hashlib.md5(data).hexdigest()


class FwMd5Test(unittest.TestCase):
    def setUp(self):
        self.logger = logging.getLogger("fw-md5-test")

    def test_parse_md5sum_lines(self):
        text = (
            "dfdcac0bd6a3defdd79622406c630f6c  ./sw0/all_image.bin\n"
            "86f57508a525153633d4c1d17e7e0442 *spl_image.bin\n"
            "\n# comment\n"
        )
        rows = parse_md5_manifest(text)
        self.assertEqual(rows[0][1], "sw0/all_image.bin")
        self.assertEqual(rows[1][1], "spl_image.bin")
        self.assertEqual(len(rows), 2)

    def test_package_matches(self):
        with tempfile.TemporaryDirectory() as root:
            sub = os.path.join(root, "sw0_cfg0")
            os.makedirs(sub)
            blob = b"firmware-bytes"
            with open(os.path.join(sub, "all_image.bin"), "wb") as fh:
                fh.write(blob)
            with open(os.path.join(root, "spl_image.bin"), "wb") as fh:
                fh.write(b"spl")
            manifest = (
                "%s  ./sw0_cfg0/all_image.bin\n%s  ./spl_image.bin\n"
                % (_md5(blob), _md5(b"spl"))
            )
            with open(os.path.join(root, "md5.txt"), "w", encoding="utf-8") as fh:
                fh.write(manifest)
            verify_fw_md5(self.logger, root, required=True)

    def test_mismatch_and_missing_stop(self):
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "fw_image.bin"), "wb") as fh:
                fh.write(b"nope")
            with open(os.path.join(root, "md5.txt"), "w", encoding="utf-8") as fh:
                fh.write("%s  ./fw_image.bin\n%s  ./gone.bin\n" % (_md5(b"other"), _md5(b"x")))
            with self.assertRaises(RuntimeError) as ctx:
                verify_fw_md5(self.logger, root, required=True)
            msg = str(ctx.exception)
            self.assertIn("mismatch", msg)
            self.assertIn("missing", msg)

    def test_required_manifest_missing(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(RuntimeError):
                verify_fw_md5(self.logger, root, required=True)
            with self.assertLogs(self.logger, level="WARNING") as caught:
                verify_fw_md5(self.logger, root, required=False)
            self.assertTrue(any("no md5.txt" in line for line in caught.output))

    def test_filename_selects_debug_or_release(self):
        self.assertEqual(
            infer_release_from_filename("yunxi_yunduv104_debug_20261224.zip"),
            "debug",
        )
        self.assertEqual(
            infer_release_from_filename("/tmp/huazhi_yunduv_release_20261014.tar.gz"),
            "release",
        )
        self.assertIsNone(infer_release_from_filename("output.tar.gz"))
        self.assertEqual(release_for_local_archive("pkg_debug.zip", None), "debug")
        self.assertEqual(release_for_local_archive("pkg_debug.zip", "release"), "release")
        self.assertEqual(release_for_local_archive("output.tar.gz", None), "release")
        self.assertEqual(
            resolve_user_flash_release(None, ["a_debug.zip", "b_debug.tar.gz"]),
            "debug",
        )
        self.assertEqual(
            resolve_user_flash_release(None, ["a_debug.zip", "b_release.zip"]),
            "release",
        )

    def test_debug_release_does_not_require_manifest(self):
        self.assertFalse(md5_required_for_release("debug"))
        self.assertFalse(md5_required_for_release("DEBUG"))
        self.assertTrue(md5_required_for_release("release"))
        self.assertTrue(md5_required_for_release(""))

    def test_manifest_one_level_down(self):
        with tempfile.TemporaryDirectory() as root:
            inner = os.path.join(root, "pkg")
            os.makedirs(inner)
            with open(os.path.join(inner, "fw_image.bin"), "wb") as fh:
                fh.write(b"img")
            with open(os.path.join(inner, "md5.txt"), "w", encoding="utf-8") as fh:
                fh.write("%s  fw_image.bin\n" % _md5(b"img"))
            verify_fw_md5(self.logger, root, required=True)

    def test_git_and_svn_fallback_follow_release_rule(self):
        import inspect
        from flash_fw import flashfw_main
        src = inspect.getsource(flashfw_main.upload_fw)
        self.assertIn("md5_required_for_release(release)", src)
        self.assertNotIn("required=False", src)


if __name__ == "__main__":
    unittest.main()
