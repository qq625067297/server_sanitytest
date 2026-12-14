# coding: utf-8
# author: Sun
# date: 2024/10/31
import logging
import time
import re
import sys
import os
import argparse
try:
    import serial
except ImportError:
    os.system("pip install pyserial")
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
    return serial.Serial(serialport, BAUDRATE, timeout=read_timeout, write_timeout=5)


def _drain_available(ser, max_chunk=65536):
    waiting = ser.in_waiting
    if waiting <= 0:
        return b""
    return ser.read(min(waiting, max_chunk))


def _prompt_seen(buf):
    """True when the CLI prompt has come back after command output."""
    if not buf:
        return False
    text = buf.decode(errors="ignore")
    # Prefer prompt at end-of-stream (allow trailing whitespace/CR).
    if re.search(r"(?:^|\n|\r)cmd>\s*$", text):
        return True
    # Some firmwares print "cmd>" with trailing spaces before more padding.
    tail = text[-80:]
    return "cmd>" in tail and not re.search(r"cmd>\s*\S", tail.split("cmd>")[-1])


def _please_wait_pending(buf):
    """True while ``lm``/margin cmd said Please wait but lane table not started.

    Some firmwares echo ``cmd>`` right after the wait line (or leftover prompt
    bytes remain). Manual waits ~30s; early-exit must not treat that as done.
    """
    if not buf:
        return False
    text = buf.decode(errors="ignore")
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
        # lm: after "Please wait..." firmware is silent ~30s; ignore premature cmd>/idle.
        if _please_wait_pending(buf):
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
    try:
        ser = _open_serial(SERIALPORT, read_timeout=0.2)
        ser.write(b"\r")
        retdata = read_until_idle_or_prompt(ser, overall_timeout=3, idle_settle=0.2)
        if b'password' in retdata:
            ser.write(b"sudo@2025\r")
            retdata += read_until_idle_or_prompt(ser, overall_timeout=3, idle_settle=0.2)
        if retdata == b'':
            raise Exception("not data get")
    except serial.SerialException:
        logger.error(f"Serial port: {SERIALPORT} is busy...")
        return
    else:
        ser.write(b"\r\n")
        retdata = read_until_idle_or_prompt(ser, overall_timeout=3, idle_settle=0.2)
        if b'cmd>' in retdata:
            logger.info(f"{SERIALPORT} is command serial port")
        ser.close()
    if not SERIALPORT:
        logger.error("Cannot find command serial port")
        exit(1)


####main####
if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="serial command runner")
    parser.add_argument("--timeout", type=int, default=DEFAULT_COMMAND_TIMEOUT, help="serial command wait timeout in seconds")
    parser.add_argument("--save", default=None, help="optional path to save raw serial response bytes/text")
    parser.add_argument(
        "--early-exit", action="store_true", default=False,
        help="cmd>/idle 后立即返回，不等满 --timeout（供 lm 等长命令）",
    )
    parser.add_argument("uart")
    parser.add_argument("board")
    parser.add_argument("command", nargs='+')
    args = parser.parse_args()

    SERIALPORT = args.uart
    BOARD = args.board
    logger = set_logger(BOARD)
    checkserialport()
    try:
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
