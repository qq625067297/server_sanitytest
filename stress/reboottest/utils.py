#!/usr/bin/env python3
import subprocess
import signal
import os
import time
import paramiko

_comm_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _comm_dir not in __import__('sys').path:
    __import__('sys').path.insert(0, _comm_dir)

from comm.ssh_ops import remotecmd


def callcmd(command, timeout=120):
    if timeout is None or float(timeout) <= 0:
        timeout = 120
    pipe = subprocess.Popen(command, universal_newlines=True, stderr=subprocess.PIPE,
                        stdout=subprocess.PIPE, executable="/bin/bash", start_new_session=True, shell=True)
    try:
        output, error = pipe.communicate(timeout=timeout)
        ret = pipe.returncode
        return ret == 0, output if ret == 0 else error
    except subprocess.TimeoutExpired:
        try:
            os.killpg(pipe.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            output, error = pipe.communicate(timeout=1)
        except Exception:
            output, error = "", ""
        timeout_msg = f"command timeout after {timeout}s: {command}"
        return False, error or output or timeout_msg


def remote_capture_output(logger, host, username, password, cmd, timeout):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    effective_timeout = float(timeout) if timeout else 120.0
    try:
        client.connect(
            hostname=host,
            port=22,
            username=username,
            password=password,
            timeout=effective_timeout,
            banner_timeout=effective_timeout,
            auth_timeout=effective_timeout,
            allow_agent=False,
            look_for_keys=False,
        )
        stdin, stdout, stderr = client.exec_command(cmd, get_pty=False, timeout=effective_timeout)
        try:
            stdout.channel.settimeout(effective_timeout)
        except Exception:
            pass
        out_buf = ""
        err_buf = ""
        deadline = time.time() + effective_timeout
        while True:
            if stdout.channel.recv_ready():
                try:
                    out_chunk = stdout.channel.recv(4096).decode('utf-8', errors='ignore')
                    if out_chunk:
                        out_buf += out_chunk
                except Exception:
                    pass
            if stdout.channel.recv_stderr_ready():
                try:
                    err_chunk = stdout.channel.recv_stderr(4096).decode('utf-8', errors='ignore')
                    if err_chunk:
                        err_buf += err_chunk
                except Exception:
                    pass
            if stdout.channel.exit_status_ready() and not stdout.channel.recv_ready() and not stdout.channel.recv_stderr_ready():
                break
            if time.time() >= deadline:
                try:
                    stdout.channel.close()
                except Exception:
                    pass
                return 124, out_buf, err_buf
            time.sleep(0.05)
        status = stdout.channel.recv_exit_status()
        return status, out_buf, err_buf
    except Exception as e:
        return 255, "", str(e)
    finally:
        try:
            client.close()
        except Exception:
            pass


def remotecmd_retry(logger, host, username, password, cmd, connect_timeout, cmd_timeout, retries, delay, ok_status=(0,), non_retry_statuses=None, get_pty=True):
    last_status = None
    for _ in range(retries + 1):
        status = remotecmd(
            cmd, logger, host, username, password,
            connect_timeout=connect_timeout, cmd_timeout=cmd_timeout, get_pty=get_pty,
        )
        if status in ok_status:
            return status
        last_status = status
        if non_retry_statuses and status in non_retry_statuses:
            return status
        if _ < retries:
            time.sleep(delay)
    return last_status
