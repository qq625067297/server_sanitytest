import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest


def test_switchinfo_flat_deployment(tmp_path, monkeypatch):
    from comm import switchinfo

    client = Mock()
    client.upload_file.side_effect = lambda src, dst: shutil.copyfile(src, tmp_path / Path(dst).name)
    client.execute_command.return_value = (0, "")
    monkeypatch.setattr(switchinfo, "ssh_client", lambda *args: client)
    switchinfo.remote_get_check_switchinfo(Mock(), "dut", "user", "")
    assert (tmp_path / "switchinfo_usp_map.py").is_file()
    subprocess.run(
        [sys.executable, "switchinfo.py", "--help"], cwd=tmp_path, check=True,
        env={**os.environ, "PYTHONPATH": ""}, capture_output=True, timeout=30,
    )


def test_lt_upload_dependencies_do_not_expand_execution(monkeypatch):
    from lt_stress import remote_runner as lt

    expected = ["lt_loop", "mixed_stress", "multi_stress"]
    for alias in ("all", "*", "collection", "集合"):
        assert lt.parse_suites(alias) == expected
    assert lt.parse_suites("mixed_stress_all") == ["mixed_stress", "mixed_stress_kill"]
    suites = lt.parse_suites("gpu_stab")
    upload = Mock()
    monkeypatch.setattr(lt, "_tar_upload", upload)
    lt._upload_suites(None, "/unused", suites)
    assert upload.call_args[0][2] == ["gpu_stab", "multi_stress"]
    assert suites == ["gpu_stab"]


def test_rxmargin_failure_preserves_workbook(tmp_path, monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    from stress.reboottest import iteration_report, lane_margin_excel

    monkeypatch.setattr(lane_margin_excel, "add_rxmargin_sheets", Mock(side_effect=ValueError("bad row")))
    logger = Mock()
    path = iteration_report.write_excel(str(tmp_path), {}, logger=logger)
    logger.warning.assert_called_once()
    assert "RxMargin" in logger.warning.call_args[0][0]
    workbook = openpyxl.load_workbook(path, read_only=True)
    try:
        assert "运行概览" in workbook.sheetnames
        assert "问题明细" in workbook.sheetnames
    finally:
        workbook.close()
