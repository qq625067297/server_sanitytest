import io
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from lt_stress import companion_stress as cs
from nvme_perf import run_nvme_perf as nv


def test_file_target_does_not_touch_existing_file(tmp_path, monkeypatch):
    disk = {"name": "nvme9n1", "path": "/unused"}
    old = tmp_path / ".nvme_perf_nvme9n1.bin"
    old.write_bytes(b"original")
    monkeypatch.setattr(nv, "mounted_targets", lambda _: [str(tmp_path)])
    monkeypatch.setattr(nv.shutil, "which", lambda _: "/mock/fio")
    monkeypatch.setattr(nv, "_fio_json", Mock(side_effect=RuntimeError("verify failed")))
    with pytest.raises(RuntimeError, match="verify failed"):
        nv.run_one(disk, "randrw", "4k", 5, True, 1)
    assert list(tmp_path.iterdir()) == [old]
    assert old.read_bytes() == b"original"


def test_readback_eof_fails_without_spinning(monkeypatch):
    fh = io.BytesIO()
    monkeypatch.setattr(fh, "read", lambda _: b"")
    monkeypatch.setattr(fh, "fileno", lambda: 0)
    monkeypatch.setattr(nv.os, "fsync", lambda _: None)
    monkeypatch.setattr(nv, "open", lambda *args, **kw: fh, raising=False)
    clock = iter([0, 0, 2, 2])
    monkeypatch.setattr(nv.time, "monotonic", lambda: next(clock))
    with pytest.raises(RuntimeError, match="校验失败"):
        nv._py_rw("/unused", True, 1, True, 1)


def test_fio_timeout_and_zero_bytes_rejected(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 0, '{"jobs":[{"error":0}]}', ""))
    monkeypatch.setattr(nv.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="有效 I/O"):
        nv._fio_result(["mock"], 12, True)
    assert run.call_args.kwargs["timeout"] == 12


@pytest.mark.parametrize("scenario", ["ok", "early_exit", "stall", "start_error", "no_summary"])
def test_companion_lifecycle(tmp_path, monkeypatch, scenario):
    now = [0.]
    children = {}
    stop = Mock()
    disk = {"name": "nvme9n1", "bdf": "disk", "path": "/unused"}
    plan = dict(run_disk=True, run_net=True, nics_up=["port1", "port2"], disks=[disk])
    monkeypatch.setattr(cs, "plan_companions", lambda *_args, **_kwargs: plan)
    monkeypatch.setattr(cs, "_device_loss", lambda _: "")
    monkeypatch.setattr(cs, "_stop", stop)
    monkeypatch.setattr(cs.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cs.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(cs, "_sample", lambda *_, **__: [min(now[0], 4) if scenario == "stall" else now[0]] * 2)

    def launch(cmd, path, **kw):
        name = Path(path).stem
        if name == "net":
            if scenario == "start_error":
                raise OSError("net launch failed")
            assert cmd[-4:] == ["--bdf", "port1", "--bdf", "port2"]
        else:
            assert "--disk" in cmd and "nvme9n1" in cmd
            if scenario != "no_summary":
                folder = Path(cmd[cmd.index("--log-dir") + 1])
                (folder / "summary.json").write_text('{"pass":true,"cases":[{"status":"PASS"}]}')
        proc = Mock()
        proc.poll.side_effect = lambda: 0 if scenario == "early_exit" and now[0] > 6 else None
        proc.returncode = 0
        proc.wait.return_value = 0
        children[name] = proc
        return proc, io.StringIO()

    monkeypatch.setattr(cs, "_popen", launch)
    gpu = Mock(returncode=0)
    gpu.poll.side_effect = lambda: 0 if now[0] >= (100 if scenario == "stall" else 42) else None
    monkeypatch.setattr(cs.subprocess, "Popen", Mock(return_value=gpu))
    rc = cs.run_gpu_with_companions(["mock"], suite="mixed_stress", suite_argv=["--duration", "40"],
                                     log_dir=str(tmp_path), repo_root="/unused")
    assert (rc == 0) == (scenario == "ok")
    result = json.loads((tmp_path / "result.json").read_text())
    if scenario == "ok":
        assert result["overlap_s"] >= 36
    else:
        assert result["stop_reason"]
    for child in children.values():
        stop.assert_any_call(child)
