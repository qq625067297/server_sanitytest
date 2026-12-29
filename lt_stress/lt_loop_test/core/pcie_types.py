import os
import re
import shutil
import signal
import sys
import time
import argparse
import subprocess
import json
import struct
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List, Tuple, Union
from enum import IntEnum
try:
    import tomllib
except Exception:
    tomllib = None

def _strip_prefix(s: str, prefix: str) -> str:
    if s.startswith(prefix):
        return s[len(prefix):]
    return s

def _strip_0x(s: str) -> str:
    return _strip_prefix((s or "").lower().strip(), "0x")

def _run(cmd, **kwargs):
    capture_output = kwargs.pop("capture_output", None)
    if capture_output:
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)

    text = kwargs.pop("text", None)
    if text:
        kwargs.setdefault("universal_newlines", True)

    # 未显式给超时时也要返回，避免 systemctl/modprobe/ip 死等。
    kwargs.setdefault("timeout", 30)
    return subprocess.run(cmd, **kwargs)


def sysfs_write_timed(path, value, timeout_s=15.0, check_stop=None):
    """Write sysfs in a child process so a kernel D-state wait can time out."""
    script = (
        "import sys\n"
        "p, v = sys.argv[1], sys.argv[2]\n"
        "with open(p, 'w') as f:\n"
        "    f.write(v)\n"
    )
    _sysfs_child(
        [sys.executable, "-c", script, str(path), str(value)],
        timeout_s=timeout_s,
        check_stop=check_stop,
        what="写入",
        path=path,
    )


def sysfs_read_bytes_timed(path, offset, size, timeout_s=5.0):
    """Read PCI config bytes in a child process. Raises TimeoutError on hang."""
    script = (
        "import sys\n"
        "p, off, n = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])\n"
        "with open(p, 'rb') as f:\n"
        "    f.seek(off)\n"
        "    sys.stdout.buffer.write(f.read(n))\n"
    )
    return _sysfs_child(
        [sys.executable, "-c", script, str(path), str(int(offset)), str(int(size))],
        timeout_s=timeout_s,
        what="读取",
        path=path,
        capture=True,
    )


def sysfs_exists_timed(path, timeout_s=5.0):
    """Return True when the sysfs path exists. Timeout raises TimeoutError."""
    script = (
        "import os, sys\n"
        "sys.exit(0 if os.path.exists(sys.argv[1]) else 1)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.time() + float(timeout_s)
        while proc.poll() is None and time.time() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass
            raise TimeoutError("sysfs 探测超时 (>%ss): path=%s" % (timeout_s, path))
        return proc.returncode == 0
    finally:
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass


def sysfs_read_text_timed(path, timeout_s=5.0, max_bytes=64):
    """Read a small sysfs text node in a child process. Timeout raises."""
    script = (
        "import sys\n"
        "with open(sys.argv[1], 'r', encoding='utf-8', errors='ignore') as fh:\n"
        "    sys.stdout.write(fh.read(int(sys.argv[2])))\n"
    )
    raw = _sysfs_child(
        [sys.executable, "-c", script, str(path), str(int(max_bytes))],
        timeout_s=timeout_s,
        what="读取",
        path=path,
        capture=True,
    )
    return (raw or b"").decode("utf-8", "replace")


def sysfs_nvme_state_timed(root, timeout_s=5.0):
    """Return the first NVMe controller state, or None. Timeout raises."""
    script = (
        "import os, sys\n"
        "root = sys.argv[1]\n"
        "try:\n"
        "    names = os.listdir(root)\n"
        "except Exception:\n"
        "    sys.exit(0)\n"
        "for name in names:\n"
        "    st = os.path.join(root, name, 'state')\n"
        "    try:\n"
        "        if os.path.isfile(st):\n"
        "            with open(st, 'r', encoding='utf-8', errors='ignore') as fh:\n"
        "                sys.stdout.write(fh.read().strip())\n"
        "            break\n"
        "    except Exception:\n"
        "        pass\n"
    )
    raw = _sysfs_child(
        [sys.executable, "-c", script, str(root)],
        timeout_s=timeout_s,
        what="读取",
        path=root,
        capture=True,
    )
    text = (raw or b"").decode("utf-8", "replace").strip()
    return text or None


def sysfs_listdir_timed(path, timeout_s=5.0):
    """List a sysfs directory in a child process. Timeout raises."""
    script = (
        "import os, sys\n"
        "for name in os.listdir(sys.argv[1]):\n"
        "    sys.stdout.write(name + '\\n')\n"
    )
    raw = _sysfs_child(
        [sys.executable, "-c", script, str(path)],
        timeout_s=timeout_s,
        what="列举",
        path=path,
        capture=True,
    )
    text = (raw or b"").decode("utf-8", "replace")
    return [line for line in text.splitlines() if line]


def sysfs_realpath_timed(path, timeout_s=5.0):
    """Resolve a sysfs path in a child process. Timeout raises."""
    script = (
        "import os, sys\n"
        "sys.stdout.write(os.path.realpath(sys.argv[1]))\n"
    )
    raw = _sysfs_child(
        [sys.executable, "-c", script, str(path)],
        timeout_s=timeout_s,
        what="解析",
        path=path,
        capture=True,
    )
    return (raw or b"").decode("utf-8", "replace").strip()


def sysfs_driver_name_timed(link, timeout_s=5.0):
    """Return the bound driver name, or '' when unbound. Timeout raises."""
    script = (
        "import os, sys\n"
        "link = sys.argv[1]\n"
        "if os.path.islink(link) or os.path.exists(link):\n"
        "    sys.stdout.write(os.path.basename(os.readlink(link)))\n"
    )
    raw = _sysfs_child(
        [sys.executable, "-c", script, str(link)],
        timeout_s=timeout_s,
        what="读取",
        path=link,
        capture=True,
    )
    return (raw or b"").decode("utf-8", "replace").strip()


def _sysfs_child(argv, timeout_s, what, path, check_stop=None, capture=False):
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        deadline = time.time() + float(timeout_s)
        while proc.poll() is None and time.time() < deadline:
            if check_stop is not None:
                check_stop()
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass
            raise TimeoutError(
                "sysfs %s超时 (>%ss): path=%s（内核可能卡在 PCI 配置访问）"
                % (what, timeout_s, path)
            )
        out = b""
        err_b = b""
        try:
            if proc.stdout is not None:
                out = proc.stdout.read() or b""
        except Exception:
            pass
        try:
            if proc.stderr is not None:
                err_b = proc.stderr.read() or b""
        except Exception:
            pass
        if proc.returncode != 0:
            raise OSError(
                "sysfs %s失败 rc=%s path=%s err=%s"
                % (what, proc.returncode, path, err_b.decode("utf-8", "replace")[:200])
            )
        return out
    finally:
        if proc is not None:
            for stream in (proc.stdout, proc.stderr):
                if stream is None:
                    continue
                try:
                    stream.close()
                except Exception:
                    pass

def get_logger(name: str = "pcie_lt_test") -> logging.Logger:
    logger = logging.getLogger(name)
    if getattr(logger, "_initialized", False):
        return logger

    logger.setLevel(logging.INFO)
    # 设备 logger 必须是 pcie_lt_test 的子名，才能冒泡到控制台 + run.log。
    # 旧名 pcie_lt_test_dsp.* 与根 logger 无父子关系，propagate 也进不了 run.log。
    is_device_child = name.startswith("pcie_lt_test.") and name != "pcie_lt_test"
    logger.propagate = bool(is_device_child)

    if not is_device_child:
        # 根 logger：控制台；run.log 由 pcie_lt_test.py 另加 FileHandler
        formatter = logging.Formatter(
            "[%(levelname)s] %(asctime)s [%(name)s] - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setLevel(logging.INFO)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)
    # 子 logger：不挂 StreamHandler，避免与父级控制台重复；device.log 由 runner 加 FileHandler

    logger._initialized = True
    return logger


def get_device_logger(bdf: str) -> logging.Logger:
    """每设备 logger：写入 device.log，并冒泡到 pcie_lt_test（控制台 + run.log）。"""
    return get_logger(f"pcie_lt_test.dsp.{_sanitize_bdf_for_name(bdf)}")


def _sanitize_bdf_for_name(bdf: str) -> str:
    return (bdf or "").replace(":", "_").replace(".", "_").replace("/", "_")


def _bdf_log_token(bdf: str) -> str:
    """日志路径友好 BDF：0000:17:00.0 -> 0000-17-00.0"""
    return _normalize_pci_bdf(bdf or "unknown").replace(":", "-").replace("/", "-") or "unknown"


def _make_session_log_dir(log_root: str, *, tag: str = "") -> Path:
    """在日志根下创建会话目录：logs/YYYYMMDDHHMMSS[_tag]。

    若 ``log_root`` 本身已是当次目录（basename 以 14 位时间戳结尾，
    如入口/remote_runner 传入的 ``lt_loop_YYYYMMDDHHMMSS``），直接使用，
    禁止再套一层 ``YYYYMMDD_HHMMSS``。
    """
    import re

    root = Path(str(log_root or "./logs")).expanduser()
    if not root.is_absolute():
        root = Path.cwd() / root
    base = root.name or ""
    if re.search(r"20\d{12}$", base) or re.fullmatch(r"20\d{12}", base):
        root.mkdir(parents=True, exist_ok=True)
        return root.resolve()
    try:
        from comm.logger import run_stamp
        ts = run_stamp()
    except Exception:
        from datetime import datetime as _dt
        ts = _dt.now().strftime("%Y%m%d%H%M%S")
    name = f"{ts}_{tag}" if tag else ts
    session = root / name
    session.mkdir(parents=True, exist_ok=True)
    return session.resolve()


def _write_result_file(log_dir: Union[str, Path], status: str, lines: List[str]) -> Path:
    """写 RESULT.txt：首行 PASS/FAIL，便于 ls/grep 快速查阅。"""
    path = Path(log_dir) / "RESULT.txt"
    body = [str(status).upper().strip() or "UNKNOWN"] + [str(x) for x in (lines or [])]
    path.write_text("\n".join(body) + "\n", encoding="utf-8", errors="replace")
    return path


_PCI_BDF_RE = re.compile(
    r"^(?:(?P<dom>[0-9a-fA-F]{1,4}):)?"
    r"(?P<bus>[0-9a-fA-F]{1,2}):"
    r"(?P<dev>[0-9a-fA-F]{1,2})\."
    r"(?P<fn>[0-7])$"
)


def _normalize_pci_bdf(bdf: str) -> str:
    """规范成 sysfs 使用的 dddd:bb:dd.f，例如 0000:a9:0.0 -> 0000:a9:00.0。"""
    s = (bdf or "").strip()
    if not s:
        return s
    m = _PCI_BDF_RE.match(s)
    if not m:
        if s.count(":") == 1 and "." in s:
            return f"0000:{s}"
        return s
    return "%04x:%02x:%02x.%x" % (
        int(m.group("dom") or "0", 16),
        int(m.group("bus"), 16),
        int(m.group("dev"), 16),
        int(m.group("fn"), 16),
    )

class PortType(IntEnum):
    """PCIe 端口类型"""
    DSP = 0   # Downstream Port (Switch/RC 下游端口)
    USP = 1   # Upstream Port (Switch 上游端口 / EP)
    EP = 2    # Endpoint

class TestMode(IntEnum):
    """PCIe LT 测试模式 (mode 编号严格对应 Intel lt_loop Type0~7)"""
    HOT_RESET_SBR = 0           # Type0: Hot Reset + Secondary Bus Reset
    LINK_RETRAIN = 1            # Type1: Recovery via Link Retrain
    LINK_DISABLE_ENABLE = 2     # Type2: Link Disable/Enable
    D3HOT_PM_L1 = 3             # Type3: D3hot (Power Management L1)
    TXEQ_REDO = 4               # Type4: TxEq Redo (Gen3/4/5)
    SPEED_CHANGE_ALL = 5        # Type5: Speed Change (Gen1-Gen5 全路径)
    SPEED_CHANGE_MINMAX = 6     # Type6: Speed Change (Gen1↔MaxLinkSpeed)
    ASPM_L1_CHECK = 7           # Type7: ASPM L1 Check

class TestAborted(RuntimeError):
    pass

def _load_config_file(path: Union[str, Path]) -> dict:
    p = Path(path).expanduser().resolve()
    raw = p.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    suffix = p.suffix.lower()

    data = None
    if suffix == ".json":
        data = json.loads(text)
    elif suffix in (".toml", ".tml"):
        if tomllib is None:
            raise RuntimeError("TOML 配置需要 Python3.11+ (tomllib)")
        data = tomllib.loads(text)
    else:
        try:
            data = json.loads(text)
        except Exception:
            if tomllib is None:
                raise
            data = tomllib.loads(text)

    if not isinstance(data, dict):
        raise ValueError("配置文件必须是对象(dict)")
    if isinstance(data.get("args"), dict):
        return dict(data["args"])
    return dict(data)

def _update_json_config_devices(config_path: Union[str, Path], devices: List[str], logger: logging.Logger) -> None:
    p = Path(config_path).expanduser().resolve()
    try:
        raw = p.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        data = json.loads(text)
        if not isinstance(data, dict):
            logger.warning("配置文件不是对象，跳过自动更新 device: %s", p)
            return
        target = data
        if isinstance(data.get("args"), dict):
            target = data["args"]
        if not isinstance(target, dict):
            logger.warning("配置文件 args 不是对象，跳过自动更新 device: %s", p)
            return
        target["device"] = list(devices)
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", errors="replace")
        logger.info("已自动更新配置文件 device 列表: %s count=%s", p, len(devices))
    except Exception as e:
        logger.warning("自动更新配置文件 device 列表失败(忽略): %s err=%s", p, e)

def _ensure_xorg_stopped(logger: logging.Logger) -> None:
    candidates = ["display-manager", "gdm", "gdm3", "lightdm", "sddm", "xdm"]
    systemctl = shutil.which("systemctl")
    if systemctl:
        active = []
        for svc in candidates:
            cp = _run([systemctl, "is-active", svc], capture_output=True, text=True, check=False)
            if (cp.stdout or "").strip() == "active":
                active.append(svc)
        if active:
            logger.warning("检测到 Xorg/Display 服务运行中: %s，准备停止", active)
            for svc in active:
                _run([systemctl, "stop", svc], capture_output=True, text=True, check=False)
            _run([systemctl, "stop", "display-manager"], capture_output=True, text=True, check=False)

    def _pgrep(names: List[str]) -> List[int]:
        pids: List[int] = []
        for n in names:
            cp = _run(["pgrep", "-x", n], capture_output=True, text=True, check=False)
            if cp.returncode == 0 and (cp.stdout or "").strip():
                for tok in (cp.stdout or "").split():
                    try:
                        pids.append(int(tok))
                    except Exception:
                        pass
        return sorted(set(pids))

    names = ["Xorg", "Xwayland"]
    pids = _pgrep(names)
    if not pids:
        logger.info("未检测到 Xorg/Xwayland 进程")
    else:
        logger.warning("检测到 Xorg/Xwayland 进程: %s，准备结束", pids)
        _run(["pkill", "-TERM", "-x", *names], capture_output=True, text=True, check=False)
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if not _pgrep(names):
                logger.info("Xorg/Xwayland 已停止")
                break
            time.sleep(0.2)
        else:
            _run(["pkill", "-KILL", "-x", *names], capture_output=True, text=True, check=False)
            time.sleep(0.5)
            if _pgrep(names):
                raise RuntimeError("无法停止 Xorg/Xwayland，请手动检查 display-manager/Xorg 占用情况")
            logger.info("Xorg/Xwayland 已停止")

    # GPU SBR/unbind 前必须释放 nvidia 占用，否则会卡在 nv_pci_remove (usage count!=0)
    _ensure_nvidia_idle(logger)


def _ensure_nvidia_idle(logger: logging.Logger) -> None:
    """停掉占用 /dev/nvidia* 的常驻进程，避免 Type0 unbind 永久 hang。

    典型占用：nvidia-persistenced、nv-hostengine(DCGM)。dmesg 常见
    \"Attempting to remove device ... with non-zero usage count\"。
    """
    systemctl = shutil.which("systemctl")
    for svc in ("nvidia-persistenced", "nvidia-dcgm", "dcgm"):
        if not systemctl:
            break
        cp = _run([systemctl, "is-active", svc], capture_output=True, text=True, check=False)
        if (cp.stdout or "").strip() == "active":
            logger.warning("停止占用 GPU 的服务: %s", svc)
            _run([systemctl, "stop", svc], capture_output=True, text=True, check=False)

    snap = shutil.which("snap")
    if snap:
        _run([snap, "stop", "dcgm"], capture_output=True, text=True, check=False)

    holders = ("nv-hostengine", "nvidia-persistenced", "dcgm")
    alive = []
    for n in holders:
        cp = _run(["pgrep", "-x", n], capture_output=True, text=True, check=False)
        if cp.returncode == 0 and (cp.stdout or "").strip():
            alive.append(n)
    if not alive:
        # also match non -x (snap wrappers)
        cp = _run(["pgrep", "-f", "nv-hostengine"], capture_output=True, text=True, check=False)
        if cp.returncode == 0 and (cp.stdout or "").strip():
            alive.append("nv-hostengine")
    if not alive:
        logger.info("未检测到 nvidia-persistenced/nv-hostengine 占用")
        return

    logger.warning("检测到 GPU 占用进程 %s，准备结束以便 Type0 unbind", alive)
    for n in holders:
        _run(["pkill", "-TERM", "-x", n], capture_output=True, text=True, check=False)
    _run(["pkill", "-TERM", "-f", "nv-hostengine"], capture_output=True, text=True, check=False)
    time.sleep(1.0)
    for n in holders:
        _run(["pkill", "-KILL", "-x", n], capture_output=True, text=True, check=False)
    _run(["pkill", "-KILL", "-f", "nv-hostengine"], capture_output=True, text=True, check=False)
    time.sleep(0.5)
    still = []
    for n in holders:
        cp = _run(["pgrep", "-x", n], capture_output=True, text=True, check=False)
        if cp.returncode == 0 and (cp.stdout or "").strip():
            still.append(n)
    if still:
        logger.warning("仍有 GPU 占用进程: %s（unbind 可能变慢或失败）", still)
    else:
        logger.info("GPU 占用进程已清理")

def _sysfs_write(path: Path, value: str) -> None:
    sysfs_write_timed(str(path), value, timeout_s=15.0)

def _reload_pci_driver(
    bdf: str,
    logger: logging.Logger,
    timeout_s: float = 12.0,
    stop_event: Optional[threading.Event] = None,
) -> bool:
    bdf = _normalize_pci_bdf(bdf)
    dev_path = Path("/sys/bus/pci/devices") / bdf
    if not sysfs_exists_timed(str(dev_path), timeout_s=5.0):
        logger.error("网卡设备不存在: %s", bdf)
        return False

    driver_link = dev_path / "driver"
    driver_name = ""
    if sysfs_exists_timed(str(driver_link), timeout_s=5.0):
        try:
            driver_name = sysfs_driver_name_timed(str(driver_link), timeout_s=5.0)
        except TimeoutError:
            raise
        except Exception:
            driver_name = ""

    module_name = ""
    try:
        mod_link = driver_link / "module"
        if sysfs_exists_timed(str(mod_link), timeout_s=5.0):
            module_name = os.path.basename(
                sysfs_realpath_timed(str(mod_link), timeout_s=5.0)
            )
    except TimeoutError:
        raise
    except Exception:
        module_name = ""

    if sysfs_exists_timed(str(driver_link), timeout_s=5.0):
        unbind = driver_link / "unbind"
        if sysfs_exists_timed(str(unbind), timeout_s=5.0):
            try:
                _sysfs_write(unbind, bdf)
                logger.info("网卡已解绑: %s", bdf)
            except Exception as e:
                logger.warning("网卡解绑失败: %s err=%s", bdf, e)
        else:
            logger.warning("未找到 unbind 节点，跳过解绑: %s", bdf)
    else:
        logger.warning("设备无 driver 绑定，尝试重载模块并重新绑定: %s", bdf)

    if module_name:
        logger.info("重载网卡驱动模块: %s", module_name)
        try:
            _run(["modprobe", "-r", module_name], capture_output=True, text=True, check=False, timeout=30)
            _run(["modprobe", module_name], capture_output=True, text=True, check=False, timeout=30)
        except subprocess.TimeoutExpired:
            logger.error("网卡模块重载超时: %s module=%s", bdf, module_name)
            return False
    else:
        logger.warning("无法识别网卡模块名，跳过 modprobe 重载: %s", bdf)

    if not driver_name:
        driver_link2 = dev_path / "driver"
        if sysfs_exists_timed(str(driver_link2), timeout_s=5.0):
            try:
                driver_name = sysfs_driver_name_timed(str(driver_link2), timeout_s=5.0)
            except TimeoutError:
                raise
            except Exception:
                driver_name = ""

    if driver_name:
        bind = Path("/sys/bus/pci/drivers") / driver_name / "bind"
        if sysfs_exists_timed(str(bind), timeout_s=5.0):
            try:
                _sysfs_write(bind, bdf)
                logger.info("网卡已绑定到驱动: %s driver=%s", bdf, driver_name)
            except Exception as e:
                logger.error("网卡绑定失败: %s driver=%s err=%s", bdf, driver_name, e)
                return False
        else:
            logger.error("未找到 bind 节点: driver=%s bdf=%s", driver_name, bdf)
            return False
    else:
        logger.error("无法识别 driver 名称，无法重新绑定: %s", bdf)
        return False

    deadline = time.time() + float(timeout_s)
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if not sysfs_exists_timed(str(dev_path), timeout_s=5.0):
            break
        if sysfs_exists_timed(str(dev_path / "driver"), timeout_s=5.0):
            net_dir = dev_path / "net"
            if sysfs_exists_timed(str(net_dir), timeout_s=5.0):
                try:
                    if sysfs_listdir_timed(str(net_dir), timeout_s=5.0):
                        return True
                except TimeoutError:
                    raise
                except Exception:
                    pass
        time.sleep(0.2)
    logger.error("网卡驱动重载后未恢复 netdev: %s", bdf)
    return False


def _ip_netns_list() -> List[str]:
    if shutil.which("ip") is None:
        return []
    cp = _run(["ip", "netns", "list"], capture_output=True, text=True, check=False)
    if cp.returncode != 0:
        return []
    out: List[str] = []
    for raw in (cp.stdout or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        out.append(s.split()[0])
    return out


def _bdf_locate_ifname_any_ns(bdf: str) -> Optional[Tuple[str, str]]:
    bdf_n = _normalize_pci_bdf(bdf)
    net_dir = Path("/sys/bus/pci/devices") / bdf_n / "net"
    if sysfs_exists_timed(str(net_dir), timeout_s=5.0):
        try:
            names = sorted([name for name in sysfs_listdir_timed(str(net_dir), timeout_s=5.0) if name])
            if names:
                return ("root", names[0])
        except TimeoutError:
            raise
        except Exception:
            pass

    for ns in _ip_netns_list():
        cp = _run(
            [
                "ip",
                "netns",
                "exec",
                ns,
                "bash",
                "-lc",
                f"ls -1 '/sys/bus/pci/devices/{bdf_n}/net' 2>/dev/null | head -n1 || true",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if cp.returncode == 0:
            ifname = (cp.stdout or "").strip()
            if ifname:
                return (ns, ifname)
    return None


def _move_if_to_root(ns: str, ifname: str) -> None:
    _run(["ip", "netns", "exec", ns, "ip", "link", "set", "dev", ifname, "down"], capture_output=True, text=True, check=False)
    _run(
        ["ip", "netns", "exec", ns, "ip", "link", "set", "dev", ifname, "netns", "1"],
        capture_output=True,
        text=True,
        check=False,
    )


def _move_if_to_ns(ns: str, ifname: str) -> None:
    _run(["ip", "link", "set", "dev", ifname, "down"], capture_output=True, text=True, check=False)
    _run(["ip", "link", "set", "dev", ifname, "netns", ns], capture_output=True, text=True, check=False)



def _netns_delete(ns: str) -> None:
    _run(["ip", "netns", "exec", ns, "pkill", "-f", "iperf3"], capture_output=True, text=True, check=False)

def _read_device_list_file(path: Union[str, Path]) -> List[str]:
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"device 列表文件不存在: {p}")
    if not p.is_file():
        raise ValueError(f"device 列表路径不是文件: {p}")

    devices: List[str] = []
    with p.open("r", encoding="utf-8", errors="ignore") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            for token in line.replace(",", " ").split():
                dev = token.strip()
                if dev:
                    devices.append(dev)
    return devices

def _expand_device_args(device_args: List[str]) -> List[str]:
    devices: List[str] = []
    for item in (device_args or []):
        for part in str(item).split(","):
            token = part.strip()
            if not token:
                continue
            if token.startswith("@"):
                devices.extend(_read_device_list_file(token[1:]))
                continue
            p = Path(token).expanduser()
            if p.exists() and p.is_file():
                devices.extend(_read_device_list_file(p))
                continue
            devices.append(token)

    normalized: List[str] = []
    for dev in devices:
        nb = _normalize_pci_bdf(dev)
        normalized.append(nb if _PCI_BDF_RE.match(nb) else dev)
    return list(dict.fromkeys(normalized))


def cli_device_args(argv: Optional[List[str]] = None) -> List[str]:
    """只收集命令行里的 -d/--device，不包含配置文件默认值。"""
    args = list(sys.argv[1:] if argv is None else argv)
    out: List[str] = []
    i = 0
    while i < len(args):
        token = str(args[i])
        if token in ("-d", "--device"):
            if i + 1 < len(args):
                out.append(str(args[i + 1]))
                i += 2
                continue
        elif token.startswith("--device="):
            out.append(token.split("=", 1)[1])
        elif token.startswith("-d") and token != "-d" and not token.startswith("--"):
            out.append(token[2:])
        i += 1
    return out

def _pci_sysfs_id_hex(bdf: str, field: str) -> str:
    bdf_n = _normalize_pci_bdf(bdf)
    p = Path("/sys/bus/pci/devices") / bdf_n / field
    try:
        if not sysfs_exists_timed(str(p), timeout_s=5.0):
            return ""
        v = sysfs_read_text_timed(str(p), timeout_s=5.0, max_bytes=64).strip()
        return _strip_0x(v)
    except TimeoutError:
        raise
    except Exception:
        return ""

def _is_full_bdf_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    s = name.strip()
    if len(s) != 12:
        return False
    if s[4] != ":" or s[7] != ":" or s[10] != ".":
        return False
    if s[11] not in "01234567":
        return False
    for i, ch in enumerate(s):
        if i in (4, 7, 10):
            continue
        if ch not in "0123456789abcdefABCDEF":
            return False
    return True

def _sysfs_list_pci_bdfs() -> List[str]:
    out: List[str] = []
    try:
        for name in sysfs_listdir_timed("/sys/bus/pci/devices", timeout_s=5.0):
            if _is_full_bdf_name(name):
                out.append(name.lower())
    except TimeoutError:
        raise
    except Exception:
        return []
    return sorted(out)

def _bdf_bus_hex(bdf: str) -> str:
    b = _normalize_pci_bdf(bdf)
    return b.split(":")[1].lower()

def _bdf_domain_hex(bdf: str) -> str:
    return _normalize_pci_bdf(bdf).split(":")[0].lower()

def _pcie_speed_str(code: int) -> str:
    speed_map = {1: "2.5GT/s", 2: "5GT/s", 3: "8GT/s", 4: "16GT/s", 5: "32GT/s", 6: "64GT/s"}
    return speed_map.get(int(code), "Unknown")

def _auto_detect_switch_dsp_devices(
    logger: logging.Logger,
    stop_event: threading.Event,
    vendor_id: str = "205e",
    device_id: str = "",
    include_dsp: bool = True,
    include_usp: bool = False,
) -> Tuple[List[str], int, int]:
    from .pcie_device import _auto_detect_switch_dsp_devices as _real_impl
    return _real_impl(
        logger, stop_event, vendor_id, device_id,
        include_dsp=include_dsp, include_usp=include_usp,
    )


def _check_dsp_downstream_link_widths(
    logger: logging.Logger,
    stop_event: threading.Event,
    dsp_bdfs: List[str],
    switch_vendor_id: str,
) -> None:
    from .pcie_device import _check_dsp_downstream_link_widths as _real_impl
    _real_impl(logger, stop_event, dsp_bdfs, switch_vendor_id)


class PCIeCapabilities:
    def __init__(
        self,
        port_type: PortType,
        link_cap_speed: str,
        link_cap_width: int,
        current_speed: str,
        current_width: int,
        target_link_speed: int,
        max_link_speed: int,
        aspm_support: bool,
    ):
        self.port_type = port_type
        self.link_cap_speed = link_cap_speed
        self.link_cap_width = int(link_cap_width)
        self.current_speed = current_speed
        self.current_width = int(current_width)
        self.target_link_speed = int(target_link_speed)
        self.max_link_speed = int(max_link_speed)
        self.aspm_support = bool(aspm_support)

    def to_dict(self) -> Dict[str, object]:
        return {
            "port_type": int(self.port_type),
            "link_cap_speed": self.link_cap_speed,
            "link_cap_width": self.link_cap_width,
            "current_speed": self.current_speed,
            "current_width": self.current_width,
            "target_link_speed": self.target_link_speed,
            "max_link_speed": self.max_link_speed,
            "aspm_support": self.aspm_support,
        }

class TestConfig:
    def __init__(
        self,
        socket: int = 0,
        port: int = 0,
        loop_count: Optional[int] = None,
        device: Optional[str] = None,
        log_dir: str = "./logs",
        port_type: PortType = PortType.EP,
        auto_detect: bool = True,
    ):
        self.socket = int(socket)
        self.port = int(port)
        # None：run_test 按模式默认（Type5/6=100，其他=10）；有值则各模式统一用该次数
        self.loop_count = None if loop_count is None else int(loop_count)
        self.device = device
        self.log_dir = str(log_dir)
        self.port_type = port_type
        self.auto_detect = bool(auto_detect)

    def to_dict(self) -> Dict[str, object]:
        return {
            "socket": self.socket,
            "port": self.port,
            "loop_count": self.loop_count,
            "device": self.device,
            "log_dir": self.log_dir,
            "port_type": self.port_type.name if hasattr(self.port_type, "name") else str(self.port_type),
            "auto_detect": self.auto_detect,
        }

class TestResult:
    def __init__(
        self,
        mode: int,
        mode_name: str,
        total: int,
        success: int,
        failed: int,
        duration: float,
        timestamp: str,
        errors: Optional[List[str]] = None,
        dsp_specific: Optional[Dict] = None,
        skipped: int = 0,
        aborted: int = 0,
    ):
        self.mode = int(mode)
        self.mode_name = str(mode_name)
        self.total = int(total)
        self.success = int(success)
        self.failed = int(failed)
        self.skipped = int(skipped)
        self.aborted = int(aborted)
        self.duration = float(duration)
        self.timestamp = str(timestamp)
        self.errors = list(errors or [])
        self.dsp_specific = dict(dsp_specific or {})

    def to_dict(self) -> Dict[str, object]:
        return {
            "mode": self.mode,
            "mode_name": self.mode_name,
            "total": self.total,
            "success": self.success,
            "failed": self.failed,
            "skipped": self.skipped,
            "aborted": self.aborted,
            "duration": self.duration,
            "timestamp": self.timestamp,
            "errors": list(self.errors),
            "dsp_specific": dict(self.dsp_specific),
        }


def shutdown_executor_bounded(executor, logger=None, timeout_s: float = 30.0) -> bool:
    """Stop a ThreadPoolExecutor without waiting forever for a stuck worker.

    Returns True when every worker thread has exited within timeout_s.
    """
    if executor is None:
        return True
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        executor.shutdown(wait=False)
    threads = list(getattr(executor, "_threads", None) or [])
    deadline = time.time() + max(0.0, float(timeout_s))
    for th in threads:
        remain = deadline - time.time()
        if remain <= 0:
            break
        try:
            th.join(timeout=remain)
        except Exception:
            pass
    alive = [th for th in threads if th.is_alive()]
    if alive:
        names = [getattr(th, "name", "?") for th in alive]
        if logger is not None:
            try:
                logger.error("LT worker 在 %.0fs 内未退出: %s", float(timeout_s), names)
            except Exception:
                pass
        return False
    return True


# _execute_single_test 三态：True=PASS, False=FAIL, TEST_SKIP=能力/环境不支持跳过
TEST_SKIP = "SKIP"
