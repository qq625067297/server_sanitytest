import io
import subprocess
import sys
from unittest.mock import Mock

import pytest

from comm import workflow
from comm.job_config import flatten_job
from lt_stress import remote_runner as lt


def test_mixed_steps_share_dut_and_keep_explicit_ids(monkeypatch):
    job = {"dut": {"host": "dut-a", "username": "u", "password": "secret"},
           "workflow": {"steps": ["gpu_perf", "multi_stress", "gpu_perf",
                                  {"entry": "gpu_perf", "id": "gpu_perf", "host": "dut-b"}]}}
    invoke = Mock(return_value=0)
    monkeypatch.setattr(workflow, "invoke_entry", invoke)
    results = workflow.run_workflow(None, job_data=job, base_flat=flatten_job(job))
    assert [r[0] for r in results] == ["gpu_perf_2", "multi_stress", "gpu_perf_3", "gpu_perf"]
    args = [call[0][2] for call in invoke.call_args_list]
    assert [a["host"] for a in args] == ["dut-a", "dut-a", "dut-a", "dut-b"]
    assert args[1]["suite"] == "multi_stress"
    assert all(a["password"] == "secret" for a in args)


def test_unknown_step_fails_before_dispatch(monkeypatch):
    invoke = Mock()
    monkeypatch.setattr(workflow, "invoke_entry", invoke)
    with pytest.raises(ValueError, match="step\\[1\\]"):
        workflow.run_workflow(None, job_data={"workflow": {"steps": ["gpu_perf", "typo"]}}, base_flat={})
    invoke.assert_not_called()


def test_stream_preserves_output_and_exit_code():
    log = io.StringIO()
    rc = lt._stream_ssh([sys.executable, "-c", "print('ready'); raise SystemExit(7)"], 5, log)
    assert (rc, log.getvalue()) == (7, "ready\n")


@pytest.mark.parametrize("after", ["import time; time.sleep(4)",
                                   "import os,time; os.close(1); os.close(2); time.sleep(4)",
                                   "import time\nwhile True: print('.', flush=True); time.sleep(.02)"])
def test_timeout_with_partial_output_or_closed_pipe(after):
    log = io.StringIO()
    cmd = [sys.executable, "-c", "print('ready', end='', flush=True)\n" + after]
    with pytest.raises(subprocess.TimeoutExpired):
        lt._stream_ssh(cmd, .5, log)
    assert log.getvalue().startswith("ready")


def test_remote_timeout_reports_unknown_dut_state(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(lt, "_stream_ssh", Mock(side_effect=subprocess.TimeoutExpired("ssh", 600)))
    assert lt._run_one_remote(["ssh"], "/unused", "lt_loop", [], "", 600, logger) == 124
    assert "DUT 负载状态未确认" in logger.error.call_args[0][0]
