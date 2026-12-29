import json
import os
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

from comm import entry_support, remote_run
from gpu_perf import remote_runner as gpu
from net_perf import remote_runner as net


def test_native_network_verdict_includes_failed_measurement(tmp_path):
    path = tmp_path / "summary.json"
    path.write_text(json.dumps({"verdict": "FAIL", "cases": [
        {"name": "bw", "link": "eth0", "gbps": 42, "threshold": 80, "verdict": "FAIL"},
        {"name": "latency", "verdict": "PASS"},
    ]}))
    assert net.load_summary_pass(path) == (False, ["FAIL  bw  link=eth0, gbps=42, threshold=80"])


def test_network_pass_verdict_does_not_hide_failed_case(tmp_path):
    path = tmp_path / "summary.json"
    path.write_text(json.dumps({"verdict": "PASS", "pass": True, "cases": [
        {"name": "bw", "link": "eth0", "gbps": 42, "threshold": 80, "verdict": "FAIL"},
    ]}))
    passed, fails = net.load_summary_pass(path)
    assert passed is False
    assert fails == ["FAIL  bw  link=eth0, gbps=42, threshold=80"]


def test_gpu_pass_flag_does_not_hide_failed_check(tmp_path):
    path = tmp_path / "summary.json"
    path.write_text(json.dumps({"pass": True, "checks": [
        {"ok": False, "text": "d2d bandwidth"},
    ]}))
    passed, fails = gpu.load_fail_lines(path)
    assert passed is False
    assert fails == ["FAIL  d2d bandwidth"]


def test_gpu_empty_summary_is_not_a_pass(tmp_path):
    path = tmp_path / "summary.json"
    path.write_text("{}")
    assert gpu.load_fail_lines(path) == (None, [])


def test_partial_line_deadline_and_observed_directory(monkeypatch):
    # 缩短测试时限，走真实管道和与生产一致的输出回调。
    monkeypatch.setattr(net, "stream_command",
                        lambda cmd, timeout, emit: remote_run.stream_command(cmd, .5, emit))
    logger = Mock()
    issue = Mock()
    rc, folder = net._stream_remote_ssh(
        [sys.executable, "-c"],
        "import time;print('日志: /home/net/logs/run/a.log');print('半行',end='',flush=True);time.sleep(8)",
        "/home/net", logger, on_issue=issue,
    )
    assert (rc, folder) == (124, "/home/net/logs/run")
    assert issue.call_args[0][:2] == ("execute", "execution_timeout")
    logger.info.assert_any_call("[dut] %s", "半行")


def test_archive_stall_reaped(tmp_path):
    pidfile = tmp_path / "pid"
    cmd = [sys.executable, "-c", "import os,sys,time;open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(8)",
           str(pidfile)]
    issue = Mock()
    start = time.monotonic()
    assert not remote_run.pull_tar(cmd, "/logs", tmp_path / "out", timeout=.5, on_issue=issue)
    assert time.monotonic() - start < 4
    assert issue.call_args[0][0] == "artifact_timeout"
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_archive_success_and_nonzero_producer(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "sample").write_text("ok")
    tar = "tar -C \"$0\" -cf - ."
    assert remote_run.pull_tar(["sh", "-c", tar, str(src)], "/logs", tmp_path / "out")
    assert (tmp_path / "out/sample").read_text() == "ok"
    issue = Mock()
    assert not remote_run.pull_tar(["sh", "-c", tar + ";exit 7", str(src)],
                                   "/logs", tmp_path / "out2", on_issue=issue)
    assert "rc=7" in issue.call_args[0][1]


def test_deploy_timeout_skips_execution_and_serializes_reason(tmp_path, monkeypatch):
    secret = "fake-test-password"
    monkeypatch.setattr(net.subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired([secret], 60)))
    execute = Mock()
    monkeypatch.setattr(net, "_stream_remote_ssh", execute)
    issues = []
    logger = Mock()
    logger.handlers = []
    rc, pulled = net.run_remote(logger, "dut", "user", secret, "/home/net", diagnostics=issues)
    assert (rc, pulled) == (124, None)
    execute.assert_not_called()
    monkeypatch.setattr(entry_support, "get_log_dir", lambda _: str(tmp_path))
    entry_support._emit_final_verdict(logger, "net_perf_main", False, exit_code=rc, diagnostics=issues)
    result = json.loads((tmp_path / "result.json").read_text())
    issue, = result["extra"]["diagnostics"]
    assert (issue["stage"], issue["code"]) == ("prepare", "prepare_timeout")
    assert result["exit_code"] == 124
    assert secret not in str(result)
