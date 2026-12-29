"""One-shot SSH / local helpers built on ``comm.ssh``.

Prefer this module for fire-and-forget remote calls:
  remotecmd / remotecp / reboot_host / host_isalive / callcmd

Long-lived sessions and low-level connect/read live in ``comm.ssh``.
"""
import warnings

warnings.filterwarnings(
    "ignore",
    message=r"Python 3\.8 is no longer supported",
)

import subprocess
import time
import paramiko
import sys
import os
import signal
import logging

try:
    from .ssh import (
        TRANSIENT_NET_EXCEPTIONS,
        TRANSIENT_SSH_EXCEPTIONS,
        connect_client,
        new_ssh_client,
        open_sftp,
        read_exec_output,
    )
except ImportError:
    from ssh import (
        TRANSIENT_NET_EXCEPTIONS,
        TRANSIENT_SSH_EXCEPTIONS,
        connect_client,
        new_ssh_client,
        open_sftp,
        read_exec_output,
    )


try:
    _paramiko_null_handler_inited = False
    if not _paramiko_null_handler_inited:
        _pmlogger = logging.getLogger("paramiko")
        if not any(isinstance(h, logging.NullHandler) for h in _pmlogger.handlers):
            _pmlogger.addHandler(logging.NullHandler())
            _pmlogger.propagate = False
            _pmlogger.setLevel(logging.WARNING)
        try:
            import paramiko.util as _pmutil
            _orig_tb = _pmutil.tb_strings
            _patched_tb = False
            def _tb_silent():
                ei = sys.exc_info()
                if ei and ei[0] is None:
                    return []
                etype, evalue, _tb = ei
                etype_name = getattr(etype, "__name__", str(etype)) if etype else ""
                head = f"{etype_name}: {evalue}"
                return [head]
            if getattr(_pmutil, "_tb_strings_silent_patched", False) is False:
                _pmutil.tb_strings = _tb_silent
                _pmutil._tb_strings_silent_patched = True
        except Exception:
            pass
        _paramiko_null_handler_inited = True
except Exception:
    pass


def _kill_cmd_group(pipe):
    try:
        os.killpg(pipe.pid, signal.SIGKILL)
    except Exception:
        try:
            pipe.kill()
        except Exception:
            pass
    try:
        pipe.communicate(timeout=1)
    except Exception:
        pass


def callcmd(logger, command, timeout=120, retry=2, ignore=False):
    skipped_error = ['no capabilities with that id']
    if timeout is None or float(timeout) <= 0:
        timeout = 120
    for i in range(retry):
        pipe = subprocess.Popen(command, universal_newlines=True, stderr=subprocess.PIPE,
                                stdout=subprocess.PIPE, executable="/bin/bash", start_new_session=True, shell=True)
        try:
            output, error = pipe.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_cmd_group(pipe)
            if logger:
                logger.error("Execute command %s timed out after %ss", command, timeout)
            return False, "timeout"
        ret = pipe.returncode
        if ret != 0:
            error = error.replace("\n", "").replace("\r", "")
            if any(skipped in error for skipped in skipped_error):
                logger.debug("Execute command %s failed.\n %s" % (command, error))
                return False, error
            if i == retry - 1:
                logger.error("Execute command %s failed.\n %s" % (command, error))
                return False, error
            else:
                time.sleep(.1*(i+1))
        else:
            logger.debug(
                "Execute command %s succeed.\n %s" % (command, output))
            return True, output

def _log_remote(logger, msg, quiet=False, error=False, transient=False):
    if logger is None:
        return
    if not error and quiet:
        return
    try:
        if error and transient and quiet:
            logger.debug(msg)
        elif error:
            logger.error(msg)
        else:
            logger.info(msg)
    except Exception:
        pass


def remotecmd(cmd, logger, host, username, password, timeout=120, connect_timeout=None, cmd_timeout=None, quiet=False, get_pty=True):
    client = None
    effective_connect_timeout = timeout if connect_timeout is None else connect_timeout
    effective_cmd_timeout = timeout if cmd_timeout is None else cmd_timeout
    try:
        client = new_ssh_client()
        connect_client(client, host, 22, username, password, effective_connect_timeout)
        stdin, stdout, stderr = client.exec_command(cmd, get_pty=get_pty, timeout=effective_cmd_timeout)
        try:
            stdout.channel.settimeout(effective_cmd_timeout)
        except Exception:
            pass
        deadline = time.time() + effective_cmd_timeout if effective_cmd_timeout else None
        result = read_exec_output(
            stdout.channel,
            logger,
            encoding="utf-8",
            chunk_size=1024,
            deadline=deadline,
            real_time=True,
            quiet=quiet,
            unwrap=True,
            stderr_level="error",
            swallow_recv_errors=True,
            sleep_always=True,
            collect=False,
            log_fallback=False,
        )
        if result.timed_out:
            # SSH/exec session budget (cmd_timeout), not DUT-side --flash-timeout etc.
            _log_remote(
                logger,
                "remote SSH cmd_timeout after %ss "
                "(connect_timeout=%ss; unrelated to in-cmd flags like --flash-timeout): %s"
                % (effective_cmd_timeout, effective_connect_timeout, cmd),
                error=True,
            )
            try:
                stdout.channel.close()
            except Exception:
                pass
            return 124
        return result.exit_code
    except TRANSIENT_SSH_EXCEPTIONS as e:
        short_err = f"{type(e).__name__}: {e}"
        _log_remote(logger, f"remote command transient ssh failure: {cmd}, {short_err}", quiet=quiet, error=True, transient=True)
        return 255
    except TRANSIENT_NET_EXCEPTIONS as e:
        short_err = f"{type(e).__name__}: {e}"
        _log_remote(logger, f"remote command transient net failure: {cmd}, {short_err}", quiet=quiet, error=True, transient=True)
        return 255
    except Exception as e:
        _log_remote(logger, f"remote command failed: {cmd}, error {e}", error=True)
        return 255
    finally:
        try:
            if client is not None:
                client.close()
        except Exception:
            pass

def remote_cmd(logger, command, ip='192.168.10.67', username='root', password='1', port=22, real_time_output=True, save_path=None, save_mode="w", encoding="utf-8", retry_times=3, get_pty=False, timeout=120):
    for attempt in range(retry_times):
        client = None
        try:
            client = new_ssh_client()
            client.connect(hostname=ip, port=port, username=username, password=password, timeout=30)
            stdin, stdout, stderr = client.exec_command(command, get_pty=get_pty)

            file_handle = None
            if save_path:
                save_dir = os.path.dirname(os.path.abspath(save_path))
                if save_dir:
                    os.makedirs(save_dir, exist_ok=True)
                file_handle = open(save_path, save_mode, encoding=encoding, errors="ignore")

            try:
                deadline = (time.time() + float(timeout)) if timeout else None
                result = read_exec_output(
                    stdout.channel,
                    logger,
                    encoding=encoding,
                    chunk_size=4096,
                    deadline=deadline,
                    real_time=False,
                    stdio_echo=real_time_output,
                    swallow_recv_errors=False,
                    sleep_always=False,
                    collect=True,
                    file_handle=file_handle,
                )
                if result.timed_out:
                    try:
                        stdout.channel.close()
                    except Exception:
                        pass
                    logger.error("命令执行超时 (>%ss): %s", timeout, command)
                    return False, "timeout"
                exit_code = result.exit_code
                stdout_data = result.stdout
                stderr_data = result.stderr
            finally:
                if file_handle:
                    file_handle.close()

            # 处理reboot命令返回-1的特殊情况
            if exit_code == -1 and 'reboot' in command:
                exit_code = True

            if exit_code == 0:
                logger.info(f"命令执行成功: {command}")
            return (True, stdout_data) if exit_code == 0 else (False, stderr_data)

        except Exception as e:
            logger.error(f"执行命令时发生错误: {e}")
            return False, str(e)
        finally:
            try:
                if client is not None:
                    client.close()
            except Exception:
                pass
    else:
        logger.error(f"命令执行失败: {command}, 退出码: {exit_code}")
        return False, f"命令执行失败: {command}, 退出码: {exit_code}"

def remotecp(localfile, remotefile, logger, ip='192.168.10.67', action="put", username='root', password='1', port=22, timeout=60):
    """SFTP copy with hard connect/banner/auth/channel timeouts.

    Previous Transport(ip, port) path had no socket timeout, so a dead/half-dead
    DUT after unexpected reboot could hang for tens of minutes with no logs.
    """
    effective_timeout = float(timeout) if timeout else 60.0
    client = None
    sftp = None

    try:
        client = new_ssh_client()
        connect_client(client, ip, port, username, password, effective_timeout)
        sftp = open_sftp(client, effective_timeout)

        if action == "put":
            # Prefer SFTP remove over a second SSH remotecmd (avoids double hang).
            try:
                sftp.remove(remotefile)
            except IOError:
                pass
            sftp.put(localfile, remotefile)
        elif action == "get":
            try:
                if os.path.exists(localfile):
                    os.remove(localfile)
            except Exception:
                pass
            try:
                sftp.get(remotefile, localfile)
            except Exception:
                # get() creates the local file before the remote open succeeds.
                try:
                    if os.path.isfile(localfile) and os.path.getsize(localfile) == 0:
                        os.remove(localfile)
                except OSError:
                    pass
                raise
        else:
            _log_remote(logger, f"remotecp unknown action={action}", error=True)
            return 1

        _log_remote(logger, "%s file %s success" % (["upload", "download"][action == "get"], localfile))
        return 0
    except TRANSIENT_SSH_EXCEPTIONS as e:
        _log_remote(logger, f"remotecp {action} transient ssh failure: {type(e).__name__}: {e}", error=True)
        return 255
    except TRANSIENT_NET_EXCEPTIONS as e:
        _log_remote(logger, f"remotecp {action} transient net failure: {type(e).__name__}: {e}", error=True)
        return 255
    except IOError as e:
        _log_remote(logger, f"{action} file occurs error: {e}", error=True)
        return 1
    except Exception as e:
        _log_remote(logger, f"remotecp {action} failed: {type(e).__name__}: {e}", error=True)
        return 1
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

def reboot_host(logger, host, username, password):
    """Issue soft reboot on DUT (initialize_host / legacy callers).

    Plain ``reboot`` over SSH. Accept rc 0/-1 immediately. rc 255 is ambiguous
    (never connected vs connection dropped mid-reboot): only treat as success if
    a short follow-up probe shows the host is no longer SSH-up.
    Post-flash recovery: ``reboot_and_wait_os(..., after_flash=True)`` (BMC preferred).
    """
    ret = remotecmd(
        "reboot", logger, host, username, password,
        get_pty=False, connect_timeout=30, cmd_timeout=90,
    )
    if ret is None:
        raise Exception(f"Cannot reboot {host}")
    if ret in (0, -1):
        logger.info(f"{host} reboot success (rc={ret})")
        time.sleep(60)
        return 0
    if ret == 255:
        # Ambiguous: never connected vs drop mid-reboot. Prove host is leaving.
        time.sleep(10)
        probe = remotecmd(
            "ls > /dev/null 2>&1", logger, host, username, password,
            timeout=20, connect_timeout=8, cmd_timeout=8, quiet=True, get_pty=False,
        )
        if probe == 0:
            logger.info(
                f"{host} reboot failed: remotecmd rc=255 but host still SSH-up"
            )
            return 1
        logger.info(
            f"{host} reboot success (rc=255, host no longer SSH-up; probe rc={probe})"
        )
        time.sleep(50)
        return 0
    logger.info(f"{host} reboot failed, ret is {ret}")
    return 1

def host_isalive(logger, host, username, password, timeout=600):
    """Wait until DUT accepts SSH and runs a trivial command (rc==0).

    Previously any non-None remotecmd return (including 255 connect failure)
    was treated as 'up', which falsely logged success then failed the next step.
    """
    start_time = time.time()
    time.sleep(60)
    while True:
        current_time = time.time()
        if current_time - start_time >= timeout:
            logger.error(f"Cannot link to {host} in {timeout} seconds...")
            return 1
        # quiet: avoid ERROR spam while host is still booting
        ret = remotecmd(
            'ls > /dev/null 2>&1', logger, host, username, password,
            timeout=30, connect_timeout=15, cmd_timeout=30, quiet=True,
        )
        if ret == 0:
            logger.info(f"{host} is up")
            return 0
        logger.debug("waiting %s up (ssh probe rc=%s)", host, ret)
        time.sleep(10)
