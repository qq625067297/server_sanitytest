# coding: utf-8
# author: Sun
# date: 2024/10/31
import logging
import time
import re
import sys
import os
import argparse
def _install_pyserial():
    """DUT 单文件运行时也能装 pyserial：先探外网，再用清华源，失败则 apt。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (here, os.path.dirname(here)):
        if path and path not in sys.path:
            sys.path.insert(0, path)
    try:
        from comm.ensure_deps import install_python_package
    except ImportError:
        try:
            from ensure_deps import install_python_package
        except ImportError:
            install_python_package = None
    if install_python_package is not None:
        install_python_package("pyserial", timeout=120)
        return
    try:
        import subprocess
        ping = subprocess.run(
            ["ping", "-c", "1", "-W", "2", "www.baidu.com"],
            timeout=5, check=False,
        )
        if int(ping.returncode or 0) != 0:
            return
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "pyserial",
            ],
            timeout=120,
            check=False,
        )
    except Exception:
        pass
    try:
        import serial as _serial  # noqa: F401
        return
    except ImportError:
        pass
    try:
        import subprocess
        subprocess.run(
            ["apt-get", "install", "-y", "python3-serial"],
            timeout=120, check=False,
        )
    except Exception:
        pass


try:
    import serial
except ImportError:
    # pip 卡住时不能一直等。装不上就在下面 import 失败。
    _install_pyserial()
    import serial


#筛片shell脚本名称,建议脚本放置/root目录下
SERIALPORT = "COM10"
BAUDRATE = 230400
BOARD = "EVB-03"
DEFAULT_COMMAND_TIMEOUT = 5
# After last RX byte, wait this long before treating the transfer as idle.
DEFAULT_IDLE_SETTLE = 0.35
logger = None

def set_logger(board):
    # 设置日志打印格式
    # 创建logger
    logger = logging.getLogger(board)
    logger.setLevel(logging.DEBUG)  # 设置日志级别
    # 创建控制台处理器
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.DEBUG)
    # 创建file handler
    # 创建格式器并绑定到处理器
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(lineno)s - %(message)s')
    ch.setFormatter(formatter)
    # 将处理器添加到logger
    logger.addHandler(ch)
    return logger


def _open_serial(serialport, read_timeout=0.1):
    # Short inter-byte timeout: we poll and accumulate ourselves.
    # A long Serial(timeout=wait) + sleep + single read_all() overflows the
    # kernel TTY buffer (~4KB) when commands dump large tables (e.g. ec off).
    try:
        from comm.serial_open import open_serial_timed
    except ImportError:
        from serial_open import open_serial_timed
    return open_serial_timed(
        lambda: serial.Serial(serialport, BAUDRATE, timeout=read_timeout, write_timeout=5),
        timeout_s=10.0,
    )


def _drain_available(ser, max_chunk=65536):
    waiting = ser.in_waiting
    if waiting <= 0:
        return b""
    return ser.read(min(waiting, max_chunk))


# Firmware appends NUL after Please wait and after cmd>. Decode must drop them
# before prompt matching. lm is asynchronous: Please wait is followed by silence,
# and cmd> appears when that measurement finishes.


def _serial_text(buf):
    if not buf:
        return ""
    if isinstance(buf, str):
        return buf.replace("\x00", "")
    return buf.replace(b"\x00", b"").decode(errors="ignore")


def _prompt_seen(buf):
    """True when the CLI prompt has come back after command output."""
    if not buf:
        return False
    text = _serial_text(buf)
    # Prefer prompt at end-of-stream (allow trailing whitespace/CR).
    if re.search(r"(?:^|\n|\r)cmd>\s*$", text):
        return True
    # Some firmwares print "cmd>" with trailing spaces before more padding.
    tail = text[-80:]
    return "cmd>" in tail and not re.search(r"cmd>\s*\S", tail.split("cmd>")[-1])


def _please_wait_pending(buf):
    """True while ``lm``/margin cmd said Please wait but lane table not started.

    The command is still running. Silence here is expected; cmd> comes back
    when the measurement finishes.
    """
    if not buf:
        return False
    text = _serial_text(buf)
    low = text.lower()
    if "please wait" not in low:
        return False
    # Table started → no longer in the silent measurement window.
    if re.search(r"lane\s+\d+\s*:\s*timing", text, re.I):
        return False
    if re.search(r"(?m)^\s*\d+\s+[-+]?\d", text):  # rxm numeric table
        return False
    return True


def read_until_idle_or_prompt(
    ser, overall_timeout, idle_settle=DEFAULT_IDLE_SETTLE, require_prompt=False,
    force_full_timeout=False,
):
    """Continuously drain RX until prompt/idle, or until the full timeout.

    Must keep reading while the device prints; sleeping without reading drops data.
    Absolute deadline is hard: final drain must not extend past overall_timeout
    (continuous RX used to hang until outer SSH killed the process).

    force_full_timeout: if True, never early-exit on cmd>/idle — wait the full
    overall_timeout while draining RX (used for reboottest uart commands).
    """
    deadline = time.time() + max(0.1, float(overall_timeout))
    chunks = []
    last_rx = time.time()
    got_any = False
    while time.time() < deadline:
        data = _drain_available(ser)
        if data:
            chunks.append(data)
            last_rx = time.time()
            got_any = True
            continue

        if force_full_timeout:
            # Hold the port open for the full timeout window.
            time.sleep(0.01)
            continue

        idle_for = time.time() - last_rx
        buf = b"".join(chunks)
        # lm is asynchronous. After Please wait the port stays silent until
        # the measurement finishes; cmd> is the end of that command.
        if _please_wait_pending(buf):
            if _prompt_seen(buf) and idle_for >= idle_settle:
                break
            time.sleep(0.01)
            continue
        if got_any and _prompt_seen(buf) and idle_for >= idle_settle:
            break
        if got_any and (not require_prompt) and idle_for >= max(idle_settle * 3, 1.0):
            # No more data for a while; accept even if prompt parse is messy.
            break
        time.sleep(0.01)

    # Final short drain for late bytes — never past absolute deadline.
    now = time.time()
    if now < deadline:
        end = min(now + idle_settle, deadline)
        while time.time() < end:
            data = _drain_available(ser)
            if data:
                chunks.append(data)
                end = min(time.time() + idle_settle, deadline)
            else:
                time.sleep(0.01)
    return b"".join(chunks)


def serread(address, serialport=SERIALPORT):
    ser = _open_serial(serialport, read_timeout=0.2)
    try:
        ser.reset_input_buffer()
        ser.write(b"\r\n")
        ser.write(b"regr %s\r\n" % str(address).encode("utf-8"))
        retcontent = read_until_idle_or_prompt(ser, overall_timeout=10, idle_settle=0.2)
    finally:
        ser.close()
    parsevalue = re.search(b"value = ([0-9a-f]+)", retcontent)
    return parsevalue.group(1)


def serlisten(serialport=SERIALPORT, wait_timeout=DEFAULT_COMMAND_TIMEOUT, save_path=None):
    """Read an in-flight command response. Do not send a new command.

    ``lm`` keeps measuring after the caller times out. Opening the port and
    sending ``lm`` again concatenates the late first table with a second table.
    This path only drains bytes that are already queued or still arriving.
    The input buffer is left intact so a table that arrived while the port was
    closed is not discarded.
    """
    ser = _open_serial(serialport, read_timeout=0.05)
    try:
        retcontent = read_until_idle_or_prompt(
            ser,
            overall_timeout=wait_timeout,
            idle_settle=DEFAULT_IDLE_SETTLE,
            require_prompt=True,
            force_full_timeout=False,
        )
    finally:
        ser.close()

    if save_path:
        try:
            with open(save_path, "wb") as f:
                f.write(retcontent)
        except Exception as e:
            if logger:
                logger.error(f"failed to save serial output to {save_path}: {e}")

    text = retcontent.decode(errors="ignore")
    for line in re.split(r"\r\n|\n|\r", text):
        if str(line).strip() in ("", "cmd>"):
            continue
        if logger:
            logger.info(str(line))
    has_table = re.search(r"lane\s+\d+\s*:\s*timing", text, re.I)
    if not _prompt_seen(retcontent) and not has_table:
        if logger:
            logger.error(
                "serial listen incomplete (no lane table within %ss)",
                wait_timeout,
            )
        raise TimeoutError(
            "serial listen incomplete within %ss" % wait_timeout
        )
    return retcontent


def sersend(
    cmd, serialport=SERIALPORT, wait_timeout=DEFAULT_COMMAND_TIMEOUT, save_path=None,
    force_full_timeout=None,
):
    """Send a CLI command and capture the full response by continuous drain.

    force_full_timeout:
      None → auto: True when wait_timeout >= 10 (reboot uart 默认等满窗口)
      False → 出现 cmd>/idle 即返回（lane margin ``lm`` 约 30s 打完就该结束）
    """
    ser = _open_serial(serialport, read_timeout=0.05)
    try:
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        # Nudge prompt, discard leftover banner/noise.
        ser.write(b"\r")
        read_until_idle_or_prompt(ser, overall_timeout=min(2.0, float(wait_timeout)), idle_settle=0.15)

        ser.write(f"{cmd}\r".encode("utf-8"))
        if force_full_timeout is None:
            force_full_timeout = float(wait_timeout) >= 10.0
        retcontent = read_until_idle_or_prompt(
            ser,
            overall_timeout=wait_timeout,
            idle_settle=DEFAULT_IDLE_SETTLE,
            require_prompt=True,
            force_full_timeout=bool(force_full_timeout),
        )
    finally:
        ser.close()

    if save_path:
        try:
            with open(save_path, "wb") as f:
                f.write(retcontent)
        except Exception as e:
            if logger:
                logger.error(f"failed to save serial output to {save_path}: {e}")

    text = retcontent.decode(errors="ignore")
    # Prefer splitting on both CR and LF so huge tables log cleanly.
    for line in re.split(r"\r\n|\n|\r", text):
        if str(line).strip() in ("", "cmd>"):
            continue
        if logger:
            logger.info(str(line))
    # Hard deadline may cut mid-stream; treat missing prompt as failure so we
    # do not silently pass truncated output (e.g. half a pvt getall table).
    if not _prompt_seen(retcontent):
        if logger:
            logger.error(
                "serial command incomplete (no cmd> within %ss): %s",
                wait_timeout, cmd,
            )
        raise TimeoutError(
            "serial command incomplete within %ss: %s" % (wait_timeout, cmd)
        )
    return retcontent


def checkserialport():
    """Confirm the CLI answers a carriage return before any command is sent.

    An idle switch prompt replies with ``cmd>``. No bytes means the command
    line is not accepting input, so the caller must not send the command.
    ``--listen`` does not use this probe: an in-flight ``lm`` stays silent
    until the measurement finishes.
    """
    ser = None
    retdata = b""
    try:
        ser = _open_serial(SERIALPORT, read_timeout=0.2)
        ser.write(b"\r")
        retdata = read_until_idle_or_prompt(ser, overall_timeout=3, idle_settle=0.2)
        if b"password" in retdata:
            ser.write(b"sudo@2025\r")
            retdata += read_until_idle_or_prompt(ser, overall_timeout=3, idle_settle=0.2)
        if retdata == b"":
            if logger:
                logger.error("%s 回车无回显，不发送命令", SERIALPORT)
            sys.exit(1)
        ser.write(b"\r\n")
        echoed = read_until_idle_or_prompt(ser, overall_timeout=3, idle_settle=0.2)
        if b"cmd>" in retdata or b"cmd>" in echoed:
            if logger:
                logger.info("%s is command serial port", SERIALPORT)
    except serial.SerialException:
        if logger:
            logger.error("Serial port: %s is busy...", SERIALPORT)
        return
    finally:
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass
    if not SERIALPORT:
        if logger:
            logger.error("Cannot find command serial port")
        sys.exit(1)


####main####
if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="serial command runner")
    parser.add_argument("--timeout", type=int, default=DEFAULT_COMMAND_TIMEOUT, help="serial command wait timeout in seconds")
    parser.add_argument("--save", default=None, help="optional path to save raw serial response bytes/text")
    parser.add_argument(
        "--early-exit", action="store_true", default=False,
        help="cmd>/idle 后立即返回，不等满 --timeout（供 lm 等长命令）",
    )
    parser.add_argument(
        "--listen", action="store_true", default=False,
        help="不发送命令，只收取仍在输出的回显（lm 超时后的迟到 lane 表）",
    )
    parser.add_argument("uart")
    parser.add_argument("board")
    parser.add_argument("command", nargs='*')
    args = parser.parse_args()

    SERIALPORT = args.uart
    BOARD = args.board
    logger = set_logger(BOARD)
    try:
        if args.listen:
            # Do not probe or write CR: the previous lm may still be measuring.
            serlisten(
                serialport=SERIALPORT,
                wait_timeout=args.timeout,
                save_path=args.save,
            )
        else:
            if not args.command:
                parser.error("command required unless --listen")
            checkserialport()
            sersend(
                " ".join(args.command),
                serialport=SERIALPORT,
                wait_timeout=args.timeout,
                save_path=args.save,
                force_full_timeout=False if args.early_exit else None,
            )
    except TimeoutError as e:
        if logger:
            logger.error("%s", e)
        sys.exit(124)
