import logging
import os
import signal
import sys
import subprocess
import re
import serial
import time
import threading
import argparse
import pexpect



#筛片shell脚本名称,建议脚本放置/root目录下
SERIALPORT = "COM10"
BAUDRATE = 230400
DiagTools = '/home/diagnostics_debug_ubuntu_x86_64_20260130/diagnostics'
logger = None


def set_logger(board):
    """Logger name = board (e.g. sw-0), same pattern as serial_check."""
    name = str(board or "flash_fw").strip() or "flash_fw"
    log = logging.getLogger(name)
    log.setLevel(logging.DEBUG)
    if not log.handlers:
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(logging.DEBUG)
        formatter = logging.Formatter(
            '%(asctime)s - %(name)s - %(levelname)s - %(lineno)s - %(message)s'
        )
        ch.setFormatter(formatter)
        log.addHandler(ch)
    log.propagate = False
    return log

def _open_serial(serialport, timeout=10):
    box = {}
    done = threading.Event()
    abandoned = threading.Event()

    def _open():
        try:
            port = serial.Serial(serialport, BAUDRATE, timeout=timeout, write_timeout=5)
        except Exception as exc:
            if not abandoned.is_set():
                box["err"] = exc
            done.set()
            return
        if abandoned.is_set():
            try:
                port.close()
            except Exception:
                pass
            return
        box["port"] = port
        done.set()

    worker = threading.Thread(target=_open, daemon=True)
    worker.start()
    if not done.wait(10):
        abandoned.set()
        raise Exception("Serial port open timed out: %s" % serialport)
    if "err" in box:
        raise box["err"]
    return box.get("port")


def sersend(cmd, serialport=SERIALPORT):
    ser = _open_serial(serialport, timeout=10)
    ser.write(b"\r")
    ser.write(f"{cmd}\r".encode("utf-8"))
    time.sleep(1)
    retcontent = ser.read_all()
    ser.close()
    retcontentlist = retcontent.decode(encoding="utf-8", errors="ignore").split("\r\n")
    for i in range(len(retcontentlist)):
        if str(retcontentlist[i]).strip() in ['', 'cmd>']:
            continue
        logger.info(str(retcontentlist[i]))
    return retcontent


def checkserialport(serialport=SERIALPORT):
    try:
        ser = _open_serial(serialport, timeout=10)
        ser.write(b"\r")
        time.sleep(1)
        retdata = ser.read_all()
        if b'password' in retdata:
            ser.write(b"sudo@2025\r")
        if retdata == b'':
            raise Exception("not data get")
    except serial.SerialException:
        raise Exception(f"Serial port: {serialport} is busy...")
    else:
        ser.write(b"\r\n")
        time.sleep(1)
        retdata = ser.read_all()
        if b'cmd>' in retdata:
            logger.info(f"{serialport} is available")
        else:
            raise Exception(f"{serialport} has no cmd> prompt")
    finally:
        ser.close()
    if not serialport:
        logger.error("Cannot find command serial port")
        return 1

def reboot_spl(serialport=SERIALPORT):
    checkserialport(serialport)
    sersend("reboot spl", serialport=serialport)
    sersend("d", serialport=serialport)

def flash_fw(fw_image_path, serialport=SERIALPORT, read_timeout_sec=60, flash_timeout_sec=1800):
    checkserialport(serialport)
    child = pexpect.spawn(
        DiagTools,
        ['-uart', f'{serialport}', '--baudrate', '230400'],
        encoding='utf-8',
        timeout=read_timeout_sec
    )
    index = child.expect(['UART open success'] + [pexpect.EOF, pexpect.TIMEOUT])
    if not index:
        logger.info("diagnostics command serial port is ready")
        child.sendline('d')
    else:
        logger.error("diagnostics command serial port is not ready")
        child.close()
        return 1

    index = child.expect(['Image Header Update'] + [pexpect.EOF, pexpect.TIMEOUT], timeout=5)
    logger.info("Enter Image Update mode")
    child.sendline('8')
    index = child.expect([ 'Begin execute 8:' ] + [pexpect.EOF, pexpect.TIMEOUT], timeout=5)
    logger.info("Enter all image update mode")
    process_comp = False
    child.sendline(f"File-x {fw_image_path}")
    start_time = time.time()
    while True:
        current_time = time.time()
        if current_time - start_time > flash_timeout_sec:
            logger.error(f"All image update timeout after {flash_timeout_sec}s")
            child.close()
            return 1
        index = child.expect([ re.compile(r'Progress: \d+.\d+%') ] + [pexpect.EOF, pexpect.TIMEOUT], timeout=30)
        if process_comp and index in (1, 2):
            logger.info("All image update done")
            break
        if not process_comp and index in (1, 2):
            logger.info("All image update failed")
            child.close()
            return 1
        output = child.after
        if output:
            for line in output.splitlines()[::-1]:
                line = line.strip()
                if 'Progress:' in line:
                    if line.split()[1] in ['10.00%', '20.00%', '30.00%', '40.00%', '50.00%', '60.00%','70.00%', '80.00%', '90.00%', '100.00%']:
                        logger.info(line)
                        if 'Progress: 100.00%' in line:
                            process_comp = True
                    break
    child.close()
    return 0

def reset_fw(serialport=SERIALPORT, read_timeout_sec=60):
    checkserialport(serialport)
    child = pexpect.spawn(
        DiagTools,
        ['-uart', f'{serialport}', '--baudrate', '230400'],
        encoding='utf-8',
        timeout=read_timeout_sec
    )
    index = child.expect(['UART open success'] + [pexpect.EOF, pexpect.TIMEOUT])
    if not index:
        logger.info("diagnostics command serial port is ready")
        child.sendline('d')
    else:
        logger.error("diagnostics command serial port is not ready") 
        return 1
    
    index = child.expect(['Image Header Update'] + [pexpect.EOF, pexpect.TIMEOUT], timeout=5)
    logger.info("Enter Image Update mode")
    child.sendline('9')
    index = child.expect([ 'Begin execute 9:' ] + [pexpect.EOF, pexpect.TIMEOUT], timeout=5)
    child.close()
    return 0

def get_version(serialport=SERIALPORT):
    checkserialport(serialport)
    process = subprocess.Popen(
        f"{DiagTools} -uart {serialport} --baudrate 230400 devinfo",
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except Exception:
            process.kill()
        try:
            process.communicate(timeout=1)
        except Exception:
            pass
        if logger:
            logger.error("diagnostics devinfo timed out")
        return None
    if process.returncode == 0:
        output = stdout.decode().strip().split("\n")
        FW_VERSION = None
        SWITCH_ID = None
        for i in output:
            if 'FW Version' in i.strip():
                FW_VERSION = i.strip().split(':')[1].strip()
                FW_VERSION = ''.join(x for x in FW_VERSION if x.isprintable())
            if 'Switch ID' in i.strip():
                SWITCH_ID = i.strip().split(':')[1].strip()
                SWITCH_ID = ''.join(x for x in SWITCH_ID if x.isprintable())
        if not FW_VERSION or SWITCH_ID is None or str(SWITCH_ID).strip() == "":
            if logger:
                logger.error("get switch info failed: fw=%s switch_id=%s", FW_VERSION, SWITCH_ID)
            return None
        return FW_VERSION, SWITCH_ID
    else:
        logger.error(stderr.decode().strip())
        return None

def main():
    global DiagTools, logger, SERIALPORT
    parser = argparse.ArgumentParser(description="flash firmware")
    parser.add_argument("--tool", default=DiagTools)
    parser.add_argument("--fw-image-path", default=None)
    parser.add_argument("--uart", default=None)
    parser.add_argument(
        "--board", default=None,
        help="log tag / Switch board id, e.g. sw-0 (same as serial_check)",
    )
    parser.add_argument("--flash-timeout", default=1800, type=int, help="firmware flash total timeout in seconds")

    args = parser.parse_args()
    board = args.board or "flash_fw"
    logger = set_logger(board)
    if args.tool:
        DiagTools = args.tool
    if args.uart:
        SERIALPORT = args.uart
    else:
        logger.error("Please specify uart")
        return 1
    logger.info("flash start board=%s uart=%s image=%s", board, SERIALPORT, args.fw_image_path)
    reboot_spl(serialport=SERIALPORT)
    flash_status = flash_fw(
        fw_image_path=args.fw_image_path,
        serialport=SERIALPORT,
        flash_timeout_sec=max(60, int(args.flash_timeout)),
    )
    if flash_status != 0:
        logger.error("flash firmware failed")
        return 1
    if reset_fw(serialport=SERIALPORT):
        logger.error("reset firmware failed")
        return 1
    version = get_version(serialport=SERIALPORT)
    if version is None:
        logger.error("get firmware version failed")
        return 1
    logger.info(f"firmware version: {version[0]}, switch id: {version[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)