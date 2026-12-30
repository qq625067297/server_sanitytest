"""Shared DUT deploy/run/pull plumbing for feature remote_runner modules.

``gpu_perf`` / ``net_perf`` / ``switch_stress`` / ``lt_stress`` each deploy a
script bundle to the DUT and pull only **this-run** logs back. The sshpass /
scp argv, run stamp, this-run summary lookup and tar-pull used to be copied per
feature; keep the one implementation here so the SSH plumbing is fixed once.

Only controller-side code imports this (the DUT runs the suite scripts), so the
existing ``comm.*`` layout is always available.
"""
from __future__ import annotations

import codecs
import glob
import io
import locale
import logging
import os
import shlex
import selectors
import signal
import subprocess
import time


_SSH_LIMITS = ["-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=3"]


def _stop_group(proc):
    # 只清理本次新建的控制端进程组，包括持有管道的 SSH 子进程。
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def wrap_remote_pidfile(remote_cmd, pidfile):
    """Run ``remote_cmd`` in its own session and record the session leader.

    The controller timeout only ends the local SSH client. The pid file lets
    a later stop kill the this-run DUT process group.
    """
    pid_dir = os.path.dirname(str(pidfile)) or "."
    return (
        "mkdir -p %s && setsid bash -lc %s & echo $! > %s; wait $!"
        % (shlex.quote(pid_dir), shlex.quote(str(remote_cmd)), shlex.quote(str(pidfile)))
    )


def stop_remote_suite(ssh, pidfile, logger=None, label="停止超时负载"):
    """Stop the this-run remote process group recorded in ``pidfile``."""
    if not pidfile:
        return False
    script = (
        "pid=$(cat %s 2>/dev/null || true); "
        "[ -n \"$pid\" ] || exit 1; "
        "kill -TERM -\"$pid\" 2>/dev/null || kill -TERM \"$pid\" 2>/dev/null || true; "
        "sleep 15; "
        "kill -KILL -\"$pid\" 2>/dev/null || kill -KILL \"$pid\" 2>/dev/null || true"
        % shlex.quote(str(pidfile))
    )
    try:
        proc = control_command(ssh + [script], label=label, timeout=30, check=False)
    except (OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        if logger:
            logger.error("stop remote suite failed: %s", exc)
        return False
    return proc.returncode == 0


def stream_command(cmd, timeout, emit):
    """在同一截止时间内读取输出并等待退出；emit 接收文本块而非完整行。"""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          start_new_session=True) as proc:
        try:
            decoder = io.IncrementalNewlineDecoder(
                codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors="replace"),
                translate=True,
            )
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        raise subprocess.TimeoutExpired("remote command", timeout)
                    data = os.read(proc.stdout.fileno(), 65536)
                    text = decoder.decode(data, final=not data)
                    if text:
                        emit(text)
                    if not data:
                        break
            try:
                return proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise subprocess.TimeoutExpired("remote command", timeout) from None
        except BaseException:
            _stop_group(proc)
            raise


def ssh_base(host, user, password):
    """Argv prefix for one-shot ``sshpass … ssh user@host`` commands."""
    return [
        "sshpass", "-p", str(password),
        "ssh",
        *_SSH_LIMITS,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "%s@%s" % (user, host),
    ]


def control_command(cmd, *, label, timeout=60, **kwargs):
    """准备/探测命令独立限时；不要把含 sshpass 密码的 argv 写入异常。"""
    try:
        return subprocess.run(cmd, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise TimeoutError("%s超时（%ss）" % (label, timeout)) from None


def scp(host, user, password, local, remote):
    """Copy a local file to ``remote`` on the DUT; raise on failure."""
    cmd = [
        "sshpass", "-p", str(password),
        "scp",
        *_SSH_LIMITS,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        local, "%s@%s:%s" % (user, host, remote),
    ]
    p = control_command(cmd, label="scp 上传 %s" % remote, timeout=600,
                        capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise RuntimeError(
            "scp %s -> %s failed: %s" % (local, remote, (p.stderr or "")[:300])
        )


def run_stamp() -> str:
    """``YYYYMMDDHHMMSS`` for this run; falls back if comm.logger is unavailable."""
    try:
        from comm.logger import run_stamp as _rs
        return _rs()
    except Exception:
        return time.strftime("%Y%m%d%H%M%S")


def find_this_run_summary(search_roots):
    """Resolve ``summary.json`` under **this-run** roots only (no global mtime pick).

    Order: exact file → ``root/summary.json`` → ``root/*/summary.json``
    (lexicographic last stamp name). Never ``ls -1dt`` across history.
    """
    for root in search_roots or []:
        if not root:
            continue
        if os.path.isfile(root) and root.endswith("summary.json"):
            return root
        if not os.path.isdir(root):
            continue
        direct = os.path.join(root, "summary.json")
        if os.path.isfile(direct):
            return direct
        nested = sorted(glob.glob(os.path.join(root, "*", "summary.json")))
        if nested:
            return nested[-1]
        deeper = sorted(glob.glob(os.path.join(root, "*", "*", "summary.json")))
        if deeper:
            return deeper[-1]
    return None


def pipe_transfer(source_cmd, sink_cmd, timeout):
    """两个子进程共享总时限；异常不暴露含认证参数的命令行。"""
    deadline = time.monotonic() + timeout
    with subprocess.Popen(source_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          start_new_session=True) as source:
        try:
            with subprocess.Popen(sink_cmd, stdin=source.stdout, stderr=subprocess.DEVNULL,
                                  start_new_session=True) as sink:
                source.stdout.close()
                try:
                    sink_rc = sink.wait(timeout=max(0, deadline - time.monotonic()))
                    source_rc = source.wait(timeout=max(0, deadline - time.monotonic()))
                    return source_rc, sink_rc
                except BaseException:
                    _stop_group(sink)
                    raise
        except subprocess.TimeoutExpired:
            _stop_group(source)
            raise TimeoutError("归档传输超时（%ss）" % timeout) from None
        except BaseException:
            _stop_group(source)
            raise


def upload_bundle(host, user, password, local_dir, remote_dir, names, extra_files=()):
    """Upload a flat suite directory to the DUT.

    ``names`` are files beside the suite. ``extra_files`` is a sequence of
    ``(project_relative_src, remote_relative_dst)`` for shared ``comm`` modules.
    Missing required files raise ``RuntimeError``.
    """
    ssh = ssh_base(host, user, password)
    control_command(
        ssh + ["mkdir -p %s" % shlex.quote(remote_dir)],
        label="创建远端目录", check=False,
    )
    for name in names:
        src = os.path.join(local_dir, name)
        if not os.path.isfile(src):
            raise RuntimeError("missing %s for remote upload" % src)
        scp(host, user, password, src, "%s/%s" % (remote_dir, name))
    project_root = os.path.abspath(os.path.join(local_dir, ".."))
    for rel_src, rel_dst in extra_files:
        src = os.path.join(project_root, rel_src)
        if not os.path.isfile(src):
            raise RuntimeError("missing %s for remote upload" % src)
        parent = os.path.dirname(rel_dst)
        if parent:
            control_command(
                ssh + ["mkdir -p %s" % shlex.quote("%s/%s" % (remote_dir, parent))],
                label="创建远端依赖目录", check=False,
            )
        scp(host, user, password, src, "%s/%s" % (remote_dir, rel_dst))
    return ssh


def pull_tar(ssh, remote_path, dest, timeout=300, *, on_issue=None):
    """Stream ``tar -C remote_path -cf - .`` over ssh and extract into ``dest``.

    ``ssh`` is the prefix from :func:`ssh_base`. Returns ``True`` when ``dest``
    ends up non-empty. This is the only supported pull path (no ``ls -1dt``).
    """
    if not remote_path:
        return False
    def failed(code, detail):
        if on_issue:
            on_issue(code, detail)
        else:
            logging.getLogger(__name__).warning("%s: %s (%s)", code, detail, remote_path)
        return False

    try:
        os.makedirs(dest, exist_ok=True)
        remote_rc, local_rc = pipe_transfer(
            ssh + ["tar -C %s -cf - ." % shlex.quote(remote_path)],
            ["tar", "-C", dest, "-xf", "-"], timeout,
        )
        if remote_rc or local_rc:
            return failed("artifact_transfer_failed", "远端归档/SSH rc=%s，本地解包 rc=%s" %
                          (remote_rc, local_rc))
        with os.scandir(dest) as entries:
            return any(entries) or failed("artifact_empty", "当次日志目录为空")
    except TimeoutError:
        return failed("artifact_timeout", "回收日志超时（%ss），文件可能不完整" % timeout)
    except OSError as exc:
        return failed("artifact_io_error", "控制端文件或进程操作失败：%s" % exc)
