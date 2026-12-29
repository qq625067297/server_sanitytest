"""SSH primitives and long-lived ``SSHClient`` sessions.

Low-level: ``new_ssh_client`` / ``connect_client`` / ``open_sftp`` / ``read_exec_output``.
Session API: ``SSHClient`` (alias ``ssh_client``).

One-shot helpers (``remotecmd`` / ``remotecp`` / …) live in ``comm.ssh_ops``.
"""
import warnings

warnings.filterwarnings(
    "ignore",
    message=r"Python 3\.8 is no longer supported",
)

import paramiko
import socket
import sys
import os
import time
import re
import threading
from typing import Optional, Tuple, Sequence


# DUT loggers print "2026-.. - sw-0 - INFO - 175 - message".
# remotecmd drops the nested timestamp/level/lineno and keeps the logger name.
_REMOTE_LOG_PREFIX_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2},\d+\s+-\s+(\S+)\s+-\s+\w+\s+-\s+\d+\s+-\s+(.*)$"
)
# PTY ONLCR turns a written CRLF into CRCRLF. Treat CR+LF as one newline so
# SOL/UART lines survive; leave a bare CR for in-place progress collapse.
_PTY_CRLF_RE = re.compile(r"\r+\n")


def _normalize_pty_newlines(text):
    """Map CRLF and PTY-doubled CR to ``\\n``; keep bare ``\\r`` progress marks."""
    return _PTY_CRLF_RE.sub("\n", str(text or ""))


def _sanitize_remote_line(line):
    """Drop PTY carriage-return progress junk; keep text after the last ``\\r``."""
    text = _normalize_pty_newlines(line).rstrip("\r\n")
    if "\r" in text:
        text = text.split("\r")[-1]
    return text.strip()


def unwrap_remote_log_line(line):
    text = _sanitize_remote_line(line)
    match = _REMOTE_LOG_PREFIX_RE.match(text)
    if not match:
        return text
    name, msg = match.group(1), match.group(2)
    if name:
        return "[%s] %s" % (name, msg)
    return msg


try:
    import paramiko.ssh_exception as _ssh_exc_mod
    _TRANSIENT_SSH_BASE = (_ssh_exc_mod.SSHException,)
    if hasattr(_ssh_exc_mod, "NoValidConnectionsError"):
        _TRANSIENT_SSH_BASE += (_ssh_exc_mod.NoValidConnectionsError,)
    if hasattr(_ssh_exc_mod, "AuthenticationException"):
        _TRANSIENT_SSH_BASE += (_ssh_exc_mod.AuthenticationException,)
    if hasattr(_ssh_exc_mod, "BadAuthenticationType"):
        _TRANSIENT_SSH_BASE += (_ssh_exc_mod.BadAuthenticationType,)
    if hasattr(_ssh_exc_mod, "ChannelException"):
        _TRANSIENT_SSH_BASE += (_ssh_exc_mod.ChannelException,)
    TRANSIENT_SSH_EXCEPTIONS = tuple(set(_TRANSIENT_SSH_BASE))
except Exception:
    TRANSIENT_SSH_EXCEPTIONS = (paramiko.SSHException,) if hasattr(paramiko, "SSHException") else (Exception,)

TRANSIENT_NET_EXCEPTIONS = (
    socket.error,
    OSError,
    EOFError,
    TimeoutError if sys.version_info >= (3, 7) else OSError,
    BrokenPipeError if hasattr(__builtins__, "BrokenPipeError") else OSError,
    ConnectionError if hasattr(__builtins__, "ConnectionError") else OSError,
    ConnectionResetError if hasattr(__builtins__, "ConnectionResetError") else OSError,
)


class ExecRead:
    def __init__(self, exit_code=None, timed_out=False, stdout="", stderr=""):
        self.exit_code = exit_code
        self.timed_out = timed_out
        self.stdout = stdout
        self.stderr = stderr


def new_ssh_client():
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    return client


def connect_client(client, host, port, username, password, timeout):
    client.connect(
        hostname=host,
        port=port,
        username=username,
        password=password,
        timeout=timeout,
        banner_timeout=timeout,
        auth_timeout=timeout,
        allow_agent=False,
        look_for_keys=False,
    )
    return client


def open_sftp(client, timeout):
    """Open an SFTP channel without waiting past ``timeout``."""
    limit = float(timeout) if timeout else 60.0
    box = {}

    def _open():
        try:
            box["sftp"] = client.open_sftp()
        except Exception as exc:
            box["err"] = exc

    worker = threading.Thread(target=_open, daemon=True)
    worker.start()
    worker.join(limit)
    if worker.is_alive():
        raise TimeoutError("open sftp timed out after %ss" % limit)
    if "err" in box:
        raise box["err"]
    sftp = box.get("sftp")
    try:
        chan = sftp.get_channel()
        if chan is not None:
            chan.settimeout(limit)
    except Exception:
        pass
    return sftp


def _emit_line(logger, line, level, unwrap, quiet, log_fallback):
    if unwrap:
        line = unwrap_remote_log_line(line)
    else:
        line = _sanitize_remote_line(line)
    if not line.strip():
        return
    if quiet and level == "info":
        return
    if logger is None:
        if log_fallback:
            stream = sys.stderr if level in ("error", "warning") else sys.stdout
            stream.write(line + "\n")
            stream.flush()
        return
    try:
        if level == "error":
            logger.error(line)
        elif level == "warning":
            logger.warning(line)
        else:
            logger.info(line)
    except Exception:
        if not log_fallback:
            return
        stream = sys.stderr if level in ("error", "warning") else sys.stdout
        stream.write(line + "\n")
        stream.flush()


def read_exec_output(
    channel,
    logger,
    encoding="utf-8",
    chunk_size=4096,
    deadline=None,
    real_time=False,
    quiet=False,
    unwrap=False,
    stderr_level="warning",
    swallow_recv_errors=False,
    sleep_always=False,
    collect=True,
    file_handle=None,
    stdio_echo=False,
    log_fallback=False,
):
    """Read one exec channel. Callers keep their own return codes and retries."""
    stdout_chunks = []
    stderr_chunks = []
    out_buf = ""
    err_buf = ""

    def take(raw, buf, level, chunks):
        if not raw:
            return buf, False
        # PTY diag tools refresh status with bare ``\r`` (no ``\n``). Keep CRLF
        # and PTY-doubled CR as one newline; collapse in-line ``\r`` progress.
        text = _normalize_pty_newlines(raw.decode(encoding, errors="ignore"))
        if collect:
            chunks.append(text)
        if stdio_echo:
            stream = sys.stderr if level in ("error", "warning") else sys.stdout
            # Echo the latest progress segment only; never leave a dangling ``\r``.
            echo = text
            if "\r" in echo:
                parts = echo.split("\n")
                echo = "\n".join(
                    p.split("\r")[-1] for p in parts
                )
            stream.write(echo)
            stream.flush()
        if file_handle:
            file_handle.write(text)
            file_handle.flush()
        buf += text
        if real_time:
            # A previous chunk may end with ``\r`` and the next start with ``\n``.
            buf = _normalize_pty_newlines(buf)
            # ``\r`` with text after it = in-place progress refresh; drop the stale
            # prefix. A trailing ``\r`` alone is kept until ``\n`` / flush so the
            # final status line (e.g. ``toggle success!!\\r``) is not discarded.
            while True:
                npos = buf.find("\n")
                rpos = buf.find("\r")
                if (
                    rpos != -1
                    and rpos + 1 < len(buf)
                    and (npos == -1 or rpos < npos)
                ):
                    buf = buf[rpos + 1 :]
                    continue
                if npos == -1:
                    break
                line, buf = buf.split("\n", 1)
                _emit_line(logger, line, level, unwrap, quiet, log_fallback)
        return buf, True

    while True:
        had_data = False
        if channel.recv_ready():
            try:
                out_buf, got = take(channel.recv(chunk_size), out_buf, "info", stdout_chunks)
                had_data = had_data or got
            except Exception:
                if not swallow_recv_errors:
                    raise
        if channel.recv_stderr_ready():
            try:
                err_buf, got = take(
                    channel.recv_stderr(chunk_size), err_buf, stderr_level, stderr_chunks
                )
                had_data = had_data or got
            except Exception:
                if not swallow_recv_errors:
                    raise
        if (
            channel.exit_status_ready()
            and not channel.recv_ready()
            and not channel.recv_stderr_ready()
        ):
            break
        if deadline and time.time() >= deadline:
            return ExecRead(
                timed_out=True,
                stdout="".join(stdout_chunks),
                stderr="".join(stderr_chunks),
            )
        if sleep_always or not had_data:
            time.sleep(0.05)

    if real_time:
        # remotecmd strips the unfinished tail before unwrapping; SSHClient keeps it.
        tail_out = out_buf.strip() if unwrap else out_buf
        tail_err = err_buf.strip() if unwrap else err_buf
        _emit_line(logger, tail_out, "info", unwrap, quiet, log_fallback)
        _emit_line(logger, tail_err, stderr_level, unwrap, quiet, log_fallback)
    return ExecRead(
        exit_code=channel.recv_exit_status(),
        stdout="".join(stdout_chunks),
        stderr="".join(stderr_chunks),
    )


class SSHClient:
    """
    SSH客户端类，提供连接、命令执行和文件传输功能
    """

    def __init__(self, logger, ip: str = '192.168.10.67', username: str = 'root',
                 password: str = '1', port: int = 22, timeout: int = 30):
        self.logger = logger
        self.ip = ip
        self.username = username
        self.password = password
        self.port = port
        self.timeout = timeout
        self.client: Optional[paramiko.SSHClient] = None
        self.sftp: Optional[paramiko.SFTPClient] = None
        self._connected = False

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _create_client(self) -> paramiko.SSHClient:
        return new_ssh_client()

    def connect(self, retry_times: int = 3, retry_delay: int = 2) -> bool:
        if self._connected and self.client:
            return True

        for attempt in range(retry_times):
            try:
                self.client = self._create_client()
                connect_client(
                    self.client, self.ip, self.port, self.username, self.password, self.timeout
                )
                self._connected = True
                self.logger.info(f"连接 {self.ip} 成功")
                return True

            except paramiko.AuthenticationException as e:
                self.logger.error(f"认证失败: {e}")
                return False

            except paramiko.SSHException as e:
                self.logger.error(f"SSH连接错误: {e}")
                if attempt < retry_times - 1:
                    self.logger.info(f"第 {attempt + 1} 次连接失败，{retry_delay}秒后重试...")
                    time.sleep(retry_delay)

            except paramiko.ssh_exception.NoValidConnectionsError as e:
                self.logger.error(f"无法连接到 {self.ip}: {e}")
                if attempt < retry_times - 1:
                    self.logger.info(f"第 {attempt + 1} 次连接失败，{retry_delay}秒后重试...")
                    time.sleep(retry_delay)

            except socket.timeout as e:
                self.logger.error(f"连接超时：无法在 {self.timeout} 秒内连接到 {self.ip}")
                if attempt < retry_times - 1:
                    self.logger.info(f"第 {attempt + 1} 次连接失败，{retry_delay}秒后重试...")
                    time.sleep(retry_delay)

            except Exception as e:
                self.logger.error(f"连接时发生未知错误: {e}")
                if attempt < retry_times - 1:
                    self.logger.info(f"第 {attempt + 1} 次连接失败，{retry_delay}秒后重试...")
                    time.sleep(retry_delay)

        self.logger.error(f"连接 {self.ip} 失败，已重试 {retry_times} 次")
        return False

    def is_connected(self) -> bool:
        if not self._connected or not self.client:
            return False
        try:
            transport = self.client.get_transport()
            return transport and transport.is_active()
        except Exception:
            self._connected = False
            return False

    def execute_command(
        self,
        command: str,
        get_pty: bool = False,
        real_time_output: bool = False,
        retry_times: int = 3,
        retry_delay: int = 2,
        expect_exit_code: Sequence[int] = (0,),
        save_path: Optional[str] = None,
        save_mode: str = "w",
        encoding: str = "utf-8",
        timeout: Optional[float] = 120,
    ) -> Tuple[bool, str]:
        """
        执行远程命令
        Args:
            command: 要执行的命令
            get_pty: 是否分配伪终端
            real_time_output: 是否实时输出结果（经 logger 写入控制台+日志文件）
            expect_exit_code: 期望的退出码集合（默认仅 0 视为成功）
            save_path: 可选，保存输出到本地文件路径（stdout/stderr 按接收顺序写入）
            save_mode: 保存模式，默认覆盖写入（"w"），也可用追加（"a"）
            encoding: 保存与解码使用的编码，默认 utf-8

        Returns:
            Tuple[bool, str]: (是否成功, 输出信息)
        """
        if not self.is_connected():
            if not self.connect():
                return False, "连接失败"

        exit_code = -1
        for attempt in range(retry_times):
            try:
                stdin, stdout, stderr = self.client.exec_command(command, get_pty=get_pty)

                file_handle = None
                if save_path:
                    save_dir = os.path.dirname(os.path.abspath(save_path))
                    if save_dir:
                        os.makedirs(save_dir, exist_ok=True)
                    file_handle = open(save_path, save_mode, encoding=encoding, errors="ignore")
                deadline = (time.time() + float(timeout)) if timeout else None
                try:
                    result = read_exec_output(
                        stdout.channel,
                        self.logger,
                        encoding=encoding,
                        chunk_size=4096,
                        deadline=deadline,
                        real_time=real_time_output,
                        quiet=False,
                        unwrap=False,
                        stderr_level="warning",
                        swallow_recv_errors=False,
                        sleep_always=False,
                        collect=True,
                        file_handle=file_handle,
                        log_fallback=True,
                    )
                    if result.timed_out:
                        self.logger.error("命令执行超时 (>%ss): %s", timeout, command)
                        try:
                            stdout.channel.close()
                        except Exception:
                            pass
                        return False, "timeout"
                    exit_code = result.exit_code
                    stdout_data = result.stdout
                    stderr_data = result.stderr
                finally:
                    if file_handle:
                        file_handle.close()

                if exit_code == -1 and 'reboot' in command:
                    exit_code = 0

                if exit_code == 0:
                    self.logger.info(f"命令执行成功: {command}")
                else:
                    self.logger.error(f"命令执行失败: {command}, 退出码: {exit_code}")
                if exit_code not in expect_exit_code:
                    self.logger.error(
                        f"命令执行失败: {command}, 退出码: {exit_code}, 期望退出码: {expect_exit_code}"
                    )
                    time.sleep(retry_delay)
                    continue
                output = stdout_data if stdout_data else stderr_data
                return exit_code, output

            except Exception as e:
                self.logger.error(f"执行命令时发生错误: {e}")
                self.close()
                if attempt < retry_times - 1:
                    time.sleep(retry_delay)
                    self.connect()
                    continue
                return -1, str(e)
        else:
            self.logger.error(f"命令执行失败: {command}, 退出码: {exit_code}")
            return -1, f"命令执行失败: {command}, 退出码: {exit_code}"

    def upload_file(self, local_path: str, remote_path: str) -> bool:
        if not self.is_connected():
            if not self.connect():
                return False

        try:
            if not self.sftp:
                self.sftp = open_sftp(self.client, self.timeout)
            self.sftp.put(local_path, remote_path)
            self.logger.info(f"文件上传成功: {local_path} -> {remote_path}")
            return True
        except Exception as e:
            self.logger.error(f"文件上传失败: {e}")
            return False

    def download_file(self, remote_path: str, local_path: str) -> bool:
        if not self.is_connected():
            if not self.connect():
                return False

        try:
            if not self.sftp:
                self.sftp = open_sftp(self.client, self.timeout)
            self.sftp.get(remote_path, local_path)
            self.logger.info(f"文件下载成功: {remote_path} -> {local_path}")
            return True
        except Exception as e:
            self.logger.error(f"文件下载失败: {e}")
            # paramiko opens the local file with "wb" before the remote open.
            # A missing remote file still leaves a 0-byte file behind.
            try:
                if os.path.isfile(local_path) and os.path.getsize(local_path) == 0:
                    os.remove(local_path)
            except OSError:
                pass
            return False

    def close(self):
        try:
            if self.sftp:
                self.sftp.close()
                self.sftp = None
            if self.client:
                self.client.close()
                self.client = None
            self._connected = False
            self.logger.info(f"已关闭与 {self.ip} 的连接")
        except Exception as e:
            self.logger.error(f"关闭连接时发生错误: {e}")

    def get_client(self) -> Optional[paramiko.SSHClient]:
        if not self.is_connected():
            self.connect()
        return self.client


ssh_client = SSHClient
