# -*- coding: utf-8 -*-
"""Hung local commands and workflow steps must return instead of waiting forever."""
import os
import subprocess
import sys
import tempfile
import time
import unittest

from comm.proc_timeout import run_bounded, wait_streaming
from comm.workflow import normalize_workflow_steps


class HangTimeoutTest(unittest.TestCase):
    def test_run_bounded_returns_124(self):
        started = time.time()
        rc = run_bounded([sys.executable, "-c", "import time; time.sleep(30)"], 1)
        self.assertEqual(rc, 124)
        self.assertLess(time.time() - started, 8)

    def test_run_bounded_kills_grandchild(self):
        pid_path = tempfile.mktemp(prefix="tree-", suffix=".pid")
        script = (
            "import subprocess, time, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'])\n"
            "open(sys.argv[1], 'w').write(str(child.pid))\n"
            "time.sleep(40)\n"
        )
        started = time.time()
        try:
            rc = run_bounded([sys.executable, "-c", script, pid_path], 1)
            self.assertEqual(rc, 124)
            self.assertLess(time.time() - started, 8)
            with open(pid_path, encoding="utf-8") as fh:
                child_pid = int(fh.read().strip())
            deadline = time.time() + 3
            alive = True
            while time.time() < deadline:
                try:
                    os.kill(child_pid, 0)
                except OSError:
                    alive = False
                    break
                time.sleep(0.1)
            self.assertFalse(alive)
        finally:
            try:
                os.remove(pid_path)
            except OSError:
                pass

    def test_streaming_wait_kills_silent_child(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
        )
        started = time.time()
        rc = wait_streaming(proc, 1)
        self.assertEqual(rc, 124)
        self.assertLess(time.time() - started, 8)
        self.assertIsNotNone(proc.poll())

    def test_workflow_keeps_timeout_s(self):
        steps = normalize_workflow_steps({
            "timeout_s": 30,
            "steps": [
                {"entry": "gpu_perf_main", "timeout_s": 12},
                "nvme_perf_main",
            ],
        })
        by_entry = {step["entry"]: step for step in steps}
        self.assertEqual(by_entry["gpu_perf_main"]["timeout_s"], 12)
        self.assertEqual(by_entry["nvme_perf_main"]["timeout_s"], 30)

    def test_workflow_rejects_bad_timeout(self):
        with self.assertRaises(ValueError):
            normalize_workflow_steps({"steps": [{"entry": "gpu_perf_main", "timeout_s": 0}]})

    def test_flash_parallel_queue_does_not_wait_forever(self):
        from flash_fw.flashfw_main import _parallel_queue_rc
        from multiprocessing import Queue

        started = time.time()
        rc = _parallel_queue_rc(Queue())
        self.assertEqual(rc, 1)
        self.assertLess(time.time() - started, 15)

    def test_callcmd_timeout_kills_child(self):
        import logging
        from comm.ssh_ops import callcmd
        started = time.time()
        ok, msg = callcmd(logging.getLogger("hang"), "sleep 30", timeout=1, retry=1)
        self.assertFalse(ok)
        self.assertEqual(msg, "timeout")
        self.assertLess(time.time() - started, 5)

    def test_reboot_callcmd_timeout_returns(self):
        from stress.reboottest.utils import callcmd
        started = time.time()
        ok, msg = callcmd("sleep 30", timeout=1)
        self.assertFalse(ok)
        self.assertIn("timeout", str(msg))
        self.assertLess(time.time() - started, 5)

    def test_stress_command_helpers_default_to_timeout(self):
        from unittest import mock
        from lt_stress.mixed_stress.core import ms_types, ms_utils
        from lt_stress.multi_stress.core import utils as multi_utils

        cases = (
            (ms_types, ms_types._run),
            (ms_utils, ms_utils._run),
            (multi_utils, multi_utils.run),
        )
        for module, runner in cases:
            seen = []

            def fake_run(cmd, **kwargs):
                seen.append(kwargs.get("timeout"))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(module.subprocess, "run", side_effect=fake_run):
                runner(["true"])
            self.assertEqual(seen, [30])
            seen.clear()
            with mock.patch.object(module.subprocess, "run", side_effect=fake_run):
                runner(["true"], timeout=180)
            self.assertEqual(seen, [180])

    def test_iperf_press_bounds_carrier_reads(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in (
            "lt_stress/lt_loop_test/iperf_press.sh",
            "lt_stress/mixed_stress/iperf_press.sh",
        ):
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("timeout 5 cat /sys/class/net/", text)
            self.assertNotIn("c=$(cat /sys/class/net/", text)
            self.assertIn("as_root_limit", text)
            self.assertIn("return 124", text)
            self.assertIn("reap_end", text)

    def test_net_sysfs_fallback_is_bounded_without_timeout(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("net_perf/net_perf_test.sh", "net_perf/ib_perf_test.sh"):
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("sysfs_limit()", text, rel)
            self.assertNotIn("        cat \"$path\"", text, rel)
            self.assertIn("wait_pid()", text, rel)
            self.assertIn("return 124", text, rel)
            self.assertIn("STRESS_SEC + 40", text, rel)
            self.assertIn("没有测试结果", text, rel)
            self.assertIn("hops", text, rel)
            self.assertIn("dur + 40", text, rel)
            self.assertIn("write_json || exit 1", text, rel)
            self.assertIn("summary.json 未写出", text, rel)
            self.assertIn("cmd_limit 60 python3", text, rel)
            self.assertIn("reap_end", text, rel)
            # GNU timeout 会把 command 当成要执行的程序，lspci 包装不能写成 timeout N command lspci。
            self.assertNotIn("timeout 20 command ", text, rel)
            self.assertNotIn("timeout 15 command ", text, rel)
            self.assertIn("command timeout 20 lspci", text, rel)
        with open(os.path.join(root, "net_perf/net_perf_test.sh"), encoding="utf-8") as fh:
            net_text = fh.read()
        self.assertIn("cmd_limit 10 iperf3 --help", net_text)
        self.assertNotIn("if ! iperf3 --help", net_text)
        mixed = os.path.join(root, "lt_stress/mixed_stress/gpu_mixed_stress_auto.py")
        with open(mixed, encoding="utf-8") as fh:
            mixed_text = fh.read()
        self.assertIn("压测线程已退出但未发出停止信号", mixed_text)
        mixed_utils = os.path.join(root, "lt_stress/mixed_stress/core/ms_utils.py")
        with open(mixed_utils, encoding="utf-8") as fh:
            mixed_utils_text = fh.read()
        self.assertIn("_kill_requested", mixed_utils_text)
        self.assertNotIn("return proc.poll() or 0", mixed_utils_text)

    def test_mixed_wait_does_not_treat_live_process_as_success(self):
        import logging
        import threading
        from lt_stress.mixed_stress.core.ms_utils import _wait_process

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        setattr(proc, "_kill_requested", True)
        started = time.time()
        try:
            rc = _wait_process(proc, logging.getLogger("mixed-wait"), threading.Event())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
        self.assertNotEqual(rc, 0)
        self.assertIsNotNone(proc.poll())
        self.assertLess(time.time() - started, 15)

    def test_remote_timeout_stops_this_run_process_group(self):
        from comm.remote_run import stop_remote_suite, wrap_remote_pidfile

        wrapped = wrap_remote_pidfile("python3 run.py", "/tmp/run/suite.pid")
        self.assertIn("setsid bash -lc", wrapped)
        self.assertIn("wait $!", wrapped)
        self.assertIn("/tmp/run/suite.pid", wrapped)

        pid_path = tempfile.mktemp(prefix="suite-", suffix=".pid")
        proc = subprocess.Popen(
            ["bash", "-lc", "sleep 30"],
            start_new_session=True,
        )
        try:
            with open(pid_path, "w", encoding="utf-8") as fh:
                fh.write(str(proc.pid))
            stopped = stop_remote_suite(["bash", "-lc"], pid_path)
            self.assertTrue(stopped)
            proc.wait(timeout=5)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
            try:
                os.remove(pid_path)
            except OSError:
                pass

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in (
            "gpu_perf/remote_runner.py",
            "nvme_perf/remote_runner.py",
            "switch_stress/remote_runner.py",
            "net_perf/remote_runner.py",
        ):
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("wrap_remote_pidfile", text, rel)
            self.assertIn("stop_remote_suite", text, rel)
        # lane_margin 控制端超时后仍等 DUT 写完 summary，不能在第一次超时就杀采集。
        with open(os.path.join(root, "comm/lane_margin_test.py"), encoding="utf-8") as fh:
            lm = fh.read()
        self.assertNotIn("stop_remote_suite", lm)

    def test_iperf_manager_fails_when_traffic_exits_zero(self):
        import logging
        import threading
        from lt_stress.lt_loop_test.core.iperf_manager import IperfManager

        stop = threading.Event()
        mgr = IperfManager(
            [sys.executable, "-c", "import time; time.sleep(0.3)"],
            cwd=__import__("pathlib").Path("."),
            logger=logging.getLogger("iperf-test"),
            stop_event=stop,
        )
        try:
            mgr.acquire()
            deadline = time.time() + 5
            while time.time() < deadline and not stop.is_set():
                time.sleep(0.05)
            self.assertTrue(stop.is_set())
            self.assertIn("rc=0", mgr._failed_reason or "")
        finally:
            mgr.shutdown()

    def test_pyserial_install_is_bounded(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("comm/resolve_uart_map.py", "comm/serial_check.py"):
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                text = fh.read()
            self.assertNotIn('os.system("pip install pyserial', text, rel)
            self.assertIn("timeout=120", text, rel)
            self.assertIn("https://pypi.tuna.tsinghua.edu.cn/simple", text, rel)
            self.assertIn("www.baidu.com", text, rel)

    def test_gpu_run_on_target_timeout_stops_remote_load(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "gpu_perf/run_on_target.sh")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("suite.pid", text)
        self.assertIn("setsid bash -lc", text)
        self.assertIn("rc\" -eq 124", text)

    def test_find_server_fails_when_remote_exit_nonzero(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "lt_stress", "find_server.sh")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("远端测试失败", text)
        self.assertIn("缺少有效 main.exitcode", text)
        self.assertIn("有机器测试失败", text)

    def test_find_server_timeout_stops_remote_load(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "lt_stress/find_server.sh")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("停止当次远端负载", text)
        self.assertIn("kill_tree", text)
        self.assertIn(".pid", text)

    def test_mixed_script_press_exit_is_failure(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "lt_stress/mixed_stress/gpu_mixed_stress_auto.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("press_proc.poll() is not None", text)
        self.assertIn("压测脚本已退出", text)

    def test_lt_executor_shutdown_returns_when_worker_stuck(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from lt_stress.lt_loop_test.core.pcie_types import shutdown_executor_bounded

        ex = ThreadPoolExecutor(max_workers=1)
        started_ev = threading.Event()

        def _stuck():
            started_ev.set()
            time.sleep(8)

        ex.submit(_stuck)
        self.assertTrue(started_ev.wait(2))
        t0 = time.time()
        finished = shutdown_executor_bounded(ex, timeout_s=1)
        self.assertFalse(finished)
        self.assertLess(time.time() - t0, 4)
        # 卡住的 worker 是非 daemon，等它自己结束，避免拖住 unittest 退出。
        for th in list(getattr(ex, "_threads", []) or []):
            th.join(timeout=10)

    def test_switchinfo_config_read_times_out(self):
        from comm.switchinfo import _read_config_bytes_timed
        tmp = tempfile.mkdtemp()
        fifo = os.path.join(tmp, "config")
        os.mkfifo(fifo)
        started = time.time()
        with self.assertRaises(TimeoutError):
            _read_config_bytes_timed(fifo, 16, timeout_s=1.0)
        self.assertLess(time.time() - started, 5.0)

    def test_live_config_timeout_still_returns_empty(self):
        from unittest.mock import patch
        from comm.switchinfo import PCIEUtils

        class Log:
            def error(self, *args, **kwargs):
                pass

        sw = PCIEUtils(Log(), mode="local")
        with patch(
            "comm.switchinfo._read_config_bytes_timed",
            side_effect=TimeoutError("read config timeout: fake"),
        ):
            self.assertEqual(sw.read_live_config("0000:17:02.0"), ("", "", ""))


if __name__ == "__main__":
    unittest.main()
