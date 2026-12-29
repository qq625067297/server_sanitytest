#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from .config import JobSpec


@dataclass
class JobResult:
    name: str
    cmd: str
    duration_s: float
    elapsed_s: float = 0.0
    launches: int = 0
    last_rc: int = 0
    ok: bool = True
    log_file: str = ""
    error: str = ""
    stopped_early: bool = False


# compare.ptx 由 make 生成，多任务同时首次启动时避免并发 make
_GPU_BURN_MAKE_LOCK = threading.Lock()


def _is_env_assignment(token: str) -> bool:
    if not token or "=" not in token or token.startswith("-"):
        return False
    key, _val = token.split("=", 1)
    if not key or key[0].isdigit():
        return False
    return all(c.isalnum() or c == "_" for c in key)


def _strip_env_prefix(tokens: List[str]) -> List[str]:
    """Drop a leading `env` and KEY=VAL assignments so argv[0] is the program."""
    i = 0
    if tokens and os.path.basename(tokens[0]) == "env":
        i = 1
    while i < len(tokens) and _is_env_assignment(tokens[i]):
        i += 1
    return tokens[i:]


def _is_gpu_burn(argv0: str) -> bool:
    base = os.path.basename(argv0)
    return "gpu_burn" in base or "gpu-burn" in base


def _rewrite_gpu_burn_seconds(cmd: str, duration_s: float) -> str:
    """If cmd looks like gpu_burn ..., ensure last numeric arg matches duration seconds."""
    try:
        tokens = shlex.split(cmd)
    except Exception:
        return cmd
    if not tokens:
        return cmd
    argv = _strip_env_prefix(tokens)
    if not argv or not _is_gpu_burn(argv[0]):
        return cmd
    secs = max(1, int(round(float(duration_s))))
    # Replace trailing integer duration if present; else append
    if len(argv) >= 2 and argv[-1].isdigit():
        argv[-1] = str(secs)
    else:
        argv.append(str(secs))
    prefix_len = len(tokens) - len(argv)
    return " ".join(shlex.quote(t) for t in (tokens[:prefix_len] + argv))


def _resolve_executable(exe: str) -> Optional[Path]:
    path = Path(exe).expanduser()
    if not path.is_absolute() and "/" not in exe:
        found = shutil.which(exe)
        if not found:
            return None
        path = Path(found)
    elif not path.is_absolute():
        path = Path.cwd() / path
    try:
        return path.resolve()
    except Exception:
        return path.absolute()


def _gpu_burn_kernel_spec(argv: List[str]) -> str:
    if "-c" in argv:
        idx = argv.index("-c")
        if idx + 1 < len(argv) and argv[idx + 1]:
            return argv[idx + 1]
    return "compare.ptx"


def _burn_dir_candidates(argv0: str, exe_path: Path) -> List[Path]:
    """Prefer the directory that actually holds compare.ptx (symlink dir, then real binary dir)."""
    dirs: List[Path] = []
    raw = Path(argv0).expanduser()
    if raw.is_absolute() or "/" in argv0:
        if not raw.is_absolute():
            raw = Path.cwd() / raw
        parent = raw.parent
        if parent.is_dir():
            dirs.append(parent)
    resolved_parent = exe_path.parent
    if resolved_parent.is_dir() and resolved_parent not in dirs:
        dirs.append(resolved_parent)
    return dirs


def _try_make_kernel(burn_dir: Path, kernel_path: Path, logger: logging.Logger) -> bool:
    """Build compare.ptx (or the named target) when sources are present but the kernel file is not."""
    if kernel_path.parent != burn_dir:
        return False
    if not (burn_dir / "Makefile").exists() or not (burn_dir / "compare.cu").exists():
        return False
    with _GPU_BURN_MAKE_LOCK:
        if kernel_path.exists():
            return True
        logger.info("未找到 %s，尝试在 %s 生成", kernel_path, burn_dir)
        try:
            cp = subprocess.run(
                ["make", "-C", str(burn_dir), kernel_path.name],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
        except Exception as e:
            logger.error("生成 %s 失败: %s", kernel_path.name, e)
            return False
        if cp.returncode != 0 or not kernel_path.exists():
            err = (cp.stderr or cp.stdout or "").strip()
            if len(err) > 800:
                err = err[-800:]
            logger.error("生成 %s 失败 rc=%s %s", kernel_path, cp.returncode, err)
            return False
    logger.info("已生成 %s", kernel_path)
    return True


def _prepare_gpu_burn_cmd(cmd: str, logger: logging.Logger) -> Tuple[str, Optional[str]]:
    """gpu_burn 用相对路径加载 compare.ptx，必须在其所在目录启动。

    同时把可执行文件改写成绝对路径，避免 cwd 切走后相对路径失效。
    非 gpu_burn 命令原样返回，cwd 为 None。
    """
    try:
        tokens = shlex.split(cmd)
    except Exception:
        return cmd, None
    if not tokens:
        return cmd, None
    argv = _strip_env_prefix(tokens)
    if not argv or not _is_gpu_burn(argv[0]):
        return cmd, None

    exe_path = _resolve_executable(argv[0])
    if exe_path is None:
        logger.warning("无法解析 gpu_burn 路径: %s（仍按原命令、原目录启动）", argv[0])
        return cmd, None

    prefix_len = len(tokens) - len(argv)
    tokens[prefix_len] = str(exe_path)
    prepared = " ".join(shlex.quote(t) for t in tokens)

    kernel_spec = _gpu_burn_kernel_spec(argv)
    kernel_abs = Path(kernel_spec).expanduser()
    candidates = _burn_dir_candidates(argv[0], exe_path)
    if not candidates:
        logger.warning("gpu_burn 目录不存在: %s", exe_path.parent)
        return prepared, None

    if kernel_abs.is_absolute():
        if not kernel_abs.exists():
            logger.warning("gpu_burn 指定的 kernel 不存在: %s", kernel_abs)
        return prepared, str(candidates[-1])

    for burn_dir in candidates:
        if (burn_dir / kernel_spec).exists():
            logger.info("gpu_burn cwd=%s kernel=%s", burn_dir, burn_dir / kernel_spec)
            return prepared, str(burn_dir)

    for burn_dir in candidates:
        if _try_make_kernel(burn_dir, burn_dir / kernel_spec, logger):
            logger.info("gpu_burn cwd=%s kernel=%s", burn_dir, burn_dir / kernel_spec)
            return prepared, str(burn_dir)

    burn_dir = candidates[0]
    logger.warning(
        "gpu_burn 将在 %s 启动，但未找到 %s（已检查: %s）",
        burn_dir,
        kernel_spec,
        ", ".join(str(d) for d in candidates),
    )
    return prepared, str(burn_dir)


_CONSOLE_LOCK = threading.Lock()


class _JobConsole:
    """把子进程输出打到终端。换行立刻打印；\\r 进度约每秒一行，避免刷屏。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.carry = ""
        self.pending_cr = ""
        self.last_cr = 0.0

    def feed(self, text: str, final: bool = False) -> None:
        data = self.carry + text
        self.carry = ""
        buf: List[str] = []
        for ch in data:
            if ch not in "\r\n":
                buf.append(ch)
                continue
            line = "".join(buf).strip()
            buf = []
            if ch == "\r":
                if not line:
                    continue
                now = time.time()
                self.pending_cr = line
                if now - self.last_cr >= 1.0:
                    self._emit(line)
                    self.last_cr = now
                    self.pending_cr = ""
            elif line:
                self.pending_cr = ""
                self._emit(line)
            elif self.pending_cr:
                self._emit(self.pending_cr)
                self.pending_cr = ""
        self.carry = "".join(buf)
        if not final:
            return
        tail = (self.pending_cr or self.carry).strip()
        if tail:
            self._emit(tail)
        self.pending_cr = ""
        self.carry = ""

    def _emit(self, line: str) -> None:
        with _CONSOLE_LOCK:
            sys.stdout.write(f"[{self.name}] {line}\n")
            sys.stdout.flush()


def _tee_job_output(stream, log_fh, console: _JobConsole) -> None:
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, bytes) else chunk
            log_fh.write(text)
            log_fh.flush()
            console.feed(text)
    finally:
        console.feed("", final=True)
        try:
            stream.close()
        except Exception:
            pass


def _terminate_process(proc: subprocess.Popen, logger: logging.Logger) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    deadline = time.time() + 10
    while time.time() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.2)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_job_for_duration(
    job: JobSpec,
    *,
    log_file: Path,
    stop_event: threading.Event,
    logger: logging.Logger,
    remaining_total_s: Optional[float] = None,
    stop_on_fail: bool = True,
) -> JobResult:
    """Run job.cmd until duration_s elapses (or stop_event).

    正常退出（rc=0）且单次很快结束的工具（p2p / nccl one-shot）会在窗口内重拉。
    非 0 退出（含 127 命令不存在）立即判失败，不再空转到窗口结束。
    """
    duration_s = float(job.duration_s)
    if remaining_total_s is not None:
        duration_s = max(0.0, min(duration_s, float(remaining_total_s)))

    result = JobResult(
        name=job.name,
        cmd=job.cmd,
        duration_s=duration_s,
        log_file=str(log_file),
    )
    if duration_s <= 0:
        result.error = "duration<=0"
        result.ok = False
        return result

    log_file.parent.mkdir(parents=True, exist_ok=True)
    # gpu_burn 从 cwd 加载 compare.ptx；切到二进制目录，并把命令改成绝对路径
    prepared_cmd, cwd = _prepare_gpu_burn_cmd(job.cmd, logger)
    cmd = _rewrite_gpu_burn_seconds(prepared_cmd, duration_s)
    result.cmd = cmd

    logger.info(
        "JOB START name=%s duration_s=%.1f cmd=%s cwd=%s log=%s",
        job.name, duration_s, cmd, cwd or "", log_file,
    )
    start = time.time()
    deadline = start + duration_s

    with log_file.open("a", encoding="utf-8", errors="replace") as lf:
        lf.write(f"\n===== JOB {job.name} start {time.strftime('%F %T')} duration_s={duration_s} =====\n")
        lf.write(f"CMD: {cmd}\n")
        if cwd:
            lf.write(f"CWD: {cwd}\n")
        lf.flush()

        while not stop_event.is_set():
            now = time.time()
            if now >= deadline:
                break
            left = deadline - now
            # For gpu_burn, rewrite seconds to remaining window each launch
            launch_cmd = _rewrite_gpu_burn_seconds(prepared_cmd, left)
            result.launches += 1
            lf.write(f"\n--- launch#{result.launches} left={left:.1f}s cmd={launch_cmd}\n")
            lf.flush()
            try:
                proc = subprocess.Popen(
                    launch_cmd,
                    shell=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    preexec_fn=os.setsid,
                    cwd=cwd,
                    bufsize=0,
                )
            except Exception as e:
                result.last_rc = 127
                result.ok = False
                result.error = f"spawn failed: {e}"
                logger.error("JOB %s spawn failed: %s", job.name, e)
                if stop_on_fail:
                    stop_event.set()
                break

            console = _JobConsole(job.name)
            tee = threading.Thread(
                target=_tee_job_output,
                args=(proc.stdout, lf, console),
                name=f"tee-{job.name}",
                daemon=True,
            )
            tee.start()

            while proc.poll() is None:
                if stop_event.is_set() or time.time() >= deadline:
                    _terminate_process(proc, logger)
                    result.stopped_early = stop_event.is_set()
                    break
                time.sleep(0.5)
            tee.join(timeout=5)

            rc = proc.poll()
            if rc is None:
                rc = -1
                result.ok = False
                result.error = "process still alive after kill"
            result.last_rc = int(rc)
            lf.write(f"--- launch#{result.launches} exit rc={rc}\n")
            lf.flush()

            if stop_event.is_set() or time.time() >= deadline:
                break
            if rc != 0:
                hint = "（命令不存在或无法执行）" if rc == 127 else ""
                result.ok = False
                result.error = f"exit rc={rc}{hint}"
                logger.error(
                    "JOB %s launch rc=%s%s，判定失败并停止（不再重试到窗口结束）",
                    job.name, rc, hint,
                )
                if stop_on_fail:
                    stop_event.set()
                break
            if job.no_restart:
                logger.warning("JOB %s exited early and no_restart=1 rc=%s", job.name, rc)
                break
            time.sleep(0.2)

    result.elapsed_s = time.time() - start
    # 窗口到点被我们杀掉（rc 可能为负）仍算成功；已经判失败的不要再改回 True
    if not result.ok:
        result.error = result.error or f"rc={result.last_rc}"
    elif result.stopped_early and stop_event.is_set():
        result.ok = False
        result.error = result.error or "stopped_by_event"
    elif result.launches == 0:
        result.ok = False
        result.error = result.error or "not_started"
    else:
        result.ok = True
    logger.info(
        "JOB END name=%s ok=%s elapsed=%.1f launches=%s last_rc=%s",
        job.name,
        result.ok,
        result.elapsed_s,
        result.launches,
        result.last_rc,
    )
    return result


def run_jobs_parallel(
    jobs: List[JobSpec],
    *,
    round_dir: Path,
    stop_event: threading.Event,
    logger: logging.Logger,
    remaining_total_s: Optional[float] = None,
    stop_on_fail: bool = True,
) -> List[JobResult]:
    results: List[Optional[JobResult]] = [None] * len(jobs)
    threads: List[threading.Thread] = []

    def _worker(idx: int, job: JobSpec) -> None:
        log_file = round_dir / f"{job.name}.log"
        results[idx] = run_job_for_duration(
            job,
            log_file=log_file,
            stop_event=stop_event,
            logger=logger,
            remaining_total_s=remaining_total_s,
            stop_on_fail=stop_on_fail,
        )

    for i, job in enumerate(jobs):
        t = threading.Thread(target=_worker, args=(i, job), daemon=True, name=f"job-{job.name}")
        threads.append(t)
        t.start()
    # 单个 job 自己有窗口。线程若卡在收尾，不能让整轮一直等下去。
    budget = 90.0
    for job in jobs:
        try:
            dur = float(job.duration_s)
        except (TypeError, ValueError):
            dur = 0.0
        if remaining_total_s is not None:
            try:
                dur = min(dur, float(remaining_total_s))
            except (TypeError, ValueError):
                pass
        budget = max(budget, dur + 90.0)
    deadline = time.time() + budget
    stuck = []
    for t in threads:
        t.join(timeout=max(0.1, deadline - time.time()))
        if t.is_alive():
            stuck.append(t.name)
            logger.error("JOB thread %s still running after %.0fs", t.name, budget)
    if stuck:
        stop_event.set()
        for idx, job in enumerate(jobs):
            if results[idx] is None:
                results[idx] = JobResult(
                    name=job.name,
                    cmd=job.cmd,
                    duration_s=float(job.duration_s or 0),
                    ok=False,
                    error="job thread did not finish",
                )
    return [r for r in results if r is not None]
