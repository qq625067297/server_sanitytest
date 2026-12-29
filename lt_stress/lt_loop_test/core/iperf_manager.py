import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional, List
import logging


class IperfManager:
    def __init__(
        self,
        cmd: List[str],
        cwd: Path,
        logger: logging.Logger,
        stop_event: threading.Event,
    ):
        self._cmd = list(cmd)
        self._cwd = cwd
        self._logger = logger
        self._stop_event = stop_event
        self._lock = threading.Lock()
        self._refcount = 0
        self._proc: Optional[subprocess.Popen] = None
        self._monitor_thread: Optional[threading.Thread] = None
        self._failed_reason: Optional[str] = None
        self._stopping = False

    def acquire(self) -> None:
        with self._lock:
            if self._failed_reason:
                raise RuntimeError(self._failed_reason)
            self._refcount += 1
            if self._proc is None or self._proc.poll() is not None:
                self._start_locked()

    def release(self) -> None:
        with self._lock:
            if self._refcount > 0:
                self._refcount -= 1
            if self._refcount == 0:
                self._stop_locked()

    def _start_locked(self) -> None:
        if self._failed_reason:
            return
        try:
            self._stopping = False
            self._logger.info("启动 iperf 打流: %s", " ".join(self._cmd))
            self._proc = subprocess.Popen(
                self._cmd,
                cwd=str(self._cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                bufsize=1,
                preexec_fn=os.setsid,
            )
            self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
            self._monitor_thread.start()
        except Exception as e:
            self._failed_reason = f"启动 iperf 打流失败: {e}"
            self._logger.error("%s", self._failed_reason)
            self._stop_event.set()

    def _drop_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        for stream in (proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except Exception:
                pass

    def _stop_locked(self) -> None:
        if self._proc is None:
            return
        if self._proc.poll() is not None:
            self._drop_proc_locked()
            return
        self._stopping = True
        try:
            os.killpg(self._proc.pid, signal.SIGTERM)
        except Exception:
            try:
                self._proc.terminate()
            except Exception:
                pass
        try:
            self._proc.wait(timeout=2 if self._stop_event.is_set() else 10)
        except Exception:
            try:
                os.killpg(self._proc.pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                self._proc.wait(timeout=2)
            except Exception:
                pass
        self._drop_proc_locked()
        self._stopping = False

    def _monitor_loop(self) -> None:
        proc = None
        with self._lock:
            proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    if self._stop_event.is_set():
                        break
                    s = line.rstrip("\n")
                    if s:
                        self._logger.info("IPERF %s", s)
        except Exception as e:
            self._logger.error("iperf 输出读取失败: %s", e)
        # stdout 关掉不等于进程已退出。继续等到退出，避免漏掉后面的打流失败。
        rc = None
        while rc is None:
            if self._stopping or self._stop_event.is_set():
                return
            rc = proc.poll()
            if rc is None:
                time.sleep(0.2)
        with self._lock:
            if self._stopping:
                return
            if self._stop_event.is_set():
                return
            # 脚本正常只会被外部停掉。还在打流时自己退出，包括 rc=0，都算失败。
            if self._failed_reason is None and self._refcount > 0:
                self._failed_reason = f"iperf 打流异常退出: rc={rc}"
                self._logger.error("%s", self._failed_reason)
                self._stop_event.set()

    def shutdown(self) -> None:
        with self._lock:
            self._refcount = 0
            self._stop_locked()
