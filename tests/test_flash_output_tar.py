#!/usr/bin/env python3
"""Flash SVN fallback uses latest/this-run tar, not newest runs/* mtime."""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import flash_fw.flashfw_main as flashfw  # noqa: E402


def _write_tar(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(payload)


class FlashOutputTarTest(unittest.TestCase):
    def test_older_latest_wins_over_newer_leftover_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            latest = os.path.join(tmp, "latest")
            latest_tar = os.path.join(latest, "output.tar.gz")
            leftover = os.path.join(tmp, "runs", "newer", "output.tar.gz")
            _write_tar(latest_tar, b"latest-image")
            _write_tar(leftover, b"leftover-image")
            now = time.time()
            os.utime(latest_tar, (now - 100, now - 100))
            os.utime(leftover, (now, now))
            with mock.patch.object(flashfw, "BUILD_DIR", tmp), \
                    mock.patch.object(flashfw, "get_fw_latest_dir", return_value=latest):
                chosen = flashfw._latest_output_tar()
            self.assertEqual(os.path.abspath(chosen), os.path.abspath(latest_tar))

    def test_missing_latest_fails_instead_of_picking_historical_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            latest = os.path.join(tmp, "latest")
            leftover = os.path.join(tmp, "runs", "oldrun", "output.tar.gz")
            os.makedirs(latest)
            _write_tar(leftover, b"historical")
            with mock.patch.object(flashfw, "BUILD_DIR", tmp), \
                    mock.patch.object(flashfw, "get_fw_latest_dir", return_value=latest):
                self.assertIsNone(flashfw._latest_output_tar())
