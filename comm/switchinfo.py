import os
import logging
import time
import sys
from collections import namedtuple
import json
import shutil
import argparse
from ctypes import *
from multiprocessing import Process, Queue
try:
    from .ssh_ops import callcmd
    from .ssh import ssh_client
    from .filemanager import save_data_file, read_data_file
except ImportError:
    try:
        from ssh_ops import callcmd
        from ssh import ssh_client
    except ImportError:
        from local_client import callcmd
        from remote_client import ssh_client
    from filemanager import save_data_file, read_data_file

# 链路绝对健康审计 / GPU speed-ignore 策略（已抽出；此处再导出，调用点不变）。
# DUT 单文件部署时退回同目录顶层模块 switchinfo_links.py。
try:
    from .switchinfo_links import *  # noqa: F401,F403
except ImportError:
    from switchinfo_links import *  # noqa: F401,F403

# 记录解析/归一化（已抽出；此处再导出，调用点不变）。
# DUT 单文件部署时退回同目录顶层模块 switchinfo_records.py。
try:
    from .switchinfo_records import *  # noqa: F401,F403
except ImportError:
    from switchinfo_records import *  # noqa: F401,F403

def _sysfs_dir_exists_timed(path, timeout_s=5.0):
    """Return True when the sysfs directory exists. Timeout raises."""
    import subprocess
    script = (
        "import os, sys\n"
        "sys.exit(0 if os.path.isdir(sys.argv[1]) else 1)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        try:
            proc.communicate(timeout=float(timeout_s))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.communicate(timeout=0.5)
            except Exception:
                pass
            raise TimeoutError("sysfs dir probe timeout: %s" % path)
        return proc.returncode == 0
    finally:
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass


def _read_config_bytes_timed(path, size, timeout_s=5.0):
    """Read PCI config in a child so a stuck config access cannot hang collect."""
    import subprocess
    script = (
        "import sys\n"
        "p, n = sys.argv[1], int(sys.argv[2])\n"
        "with open(p, 'rb') as fh:\n"
        "    sys.stdout.buffer.write(fh.read(n))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, path, str(int(size))],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, err = proc.communicate(timeout=float(timeout_s))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=0.5)
        except Exception:
            pass
        raise TimeoutError("read config timeout: %s" % path)
    if proc.returncode != 0:
        raise OSError((err or b"").decode("utf-8", "replace")[:200] or "read config failed")
    return out or b""


switch_vendorid = '205e'
mep_vd = '205e:0030'
dma_vd = '205e:0020'
ntb_vd = '205e:0010'
iep_vd = '205e:0000'
mep_sub_vd = '205e:2006'
ntb_sub_vd = '205e:2004'
dma_sub_vd = '205e:2005'
syspath = "/sys/bus/pci/devices/"
devsta_index = False
ce_index = False
ue_index = False

PCI_CLASS_MASKS = {
    # https://pcisig.com/sites/default/files/files/PCI_Code-ID_r_1_11__v24_Jan_2019.pdf
    # ordered by class hex, not alphabetically
    "scsi_controller": (0x010000, 0xFFFF00),
    "ide_interface": (0x010100, 0xFFFF00),
    "raid": (0x010400, 0xFFFFFF),
    "sata_controller": (0x010600, 0xFFFF00),
    "serial_scsi_controller": (0x010700, 0xFFFF00),
    "nvme": (0x010802, 0xFFFFFF),
    "network": (0x020000, 0xFF0000),
    "ethernet": (0x020000, 0xFFFFFF),
    "gpu": (0x030000, 0xFF0000),
    "usb": (0x0C0300, 0xFFFF00),
    "fibre_channel": (0x0C0400, 0xFFFFFF),
    "accelerators": (0x120000, 0xFF0000),
}

ERROR_CODE = {
    0: "success",
    1: "sw or ep lost",
    2: "current_speed not match cap_speed",
    4: "current_width not match cap_width",
    8: "driver lost or mismatch",
    16: "ce error",          # CESta (AER correctable)
    64: "aer cmpltto error",
    128: "devsta error",     # DevSta (PCIe Device Status)
}

ERROR_INFO_SLOTS = {
    "switch_or_ep_lost": 0,
    "current_speed_not_match_cap_speed": 1,
    "current_width_not_match_cap_width": 2,
    "driver_lost_or_mismatch": 3,
    "ce_error": 4,           # CESta only
    "other_error": 5,
    "aer_cmpltto": 6,
    "devsta_error": 7,       # DevSta only (do not mix into ce_error)
}

_STA_LABELS = {
    "devsta": "DevSta",
    "cesta": "CESta",
    "uesta": "UESta",
}


def error_info_list_to_dict(error_info):
    """Map switchinfo list slots to named keys (ERROR_INFO_SLOTS order)."""
    if isinstance(error_info, dict):
        return error_info
    if not isinstance(error_info, (list, tuple)):
        return None
    out = {}
    for name, idx in ERROR_INFO_SLOTS.items():
        if idx < len(error_info):
            out[name] = error_info[idx]
        else:
            out[name] = []
    return out


COMPARE_KEYS = (
    "device_bdf", "device_id", "vendor_id", "type", "class_code",
    "cap_speed", "cap_width", "current_speed", "current_width",
    "driver", "slot", "switchid", "parent", "children",
    "cfg_vendor_id", "cfg_device_id", "header_type",
)

# Only current_speed may be relaxed (GPU/ASPM idle downclock). current_width is always enforced.
_SPEED_RELAXABLE_KEYS = ("current_speed",)

_COMPARE_ERRINFO_SLOT_NAMES = tuple(ERROR_INFO_SLOTS.keys()) + ("uart_ce",)


def _should_skip_link_field(rec, field, ignore_link_speed=False, ignore_gpu_link_speed=False, speed_ignore_bdfs=None):
    """Relax current_speed only; never skip current_width / cap_*.

    ignore_link_speed: all devices' current_speed
    ignore_gpu_link_speed: NVIDIA/AMD/Intel GPU link group (GPU + DSP + siblings)
    """
    if field not in _SPEED_RELAXABLE_KEYS:
        return False
    if ignore_link_speed:
        return True
    if ignore_gpu_link_speed:
        if speed_ignore_bdfs is not None:
            bdf = rec.get("device_bdf") if isinstance(rec, dict) else None
            return bool(bdf and bdf in speed_ignore_bdfs)
        return _is_relaxable_gpu(rec if isinstance(rec, dict) else {})
    return False


def _is_summary_key(name):
    if not isinstance(name, str):
        return False
    if name in _COMPARE_ERRINFO_SLOT_NAMES:
        return True
    if name.endswith("_summary") or name.startswith("dmesg_") or name.startswith("aer_"):
        return True
    return False

def _pruned_record(rec, ignore_link_speed=False, ignore_gpu_link_speed=False, speed_ignore_bdfs=None):
    if hasattr(rec, "_asdict"):
        rec = rec._asdict()
    else:
        rec = dict(rec) if rec is not None else {}
    children = rec.get("children")
    if isinstance(children, list):
        rec["children"] = sorted(children)
    out = {}
    for k in COMPARE_KEYS:
        if k not in rec:
            continue
        if _should_skip_link_field(
            rec, k,
            ignore_link_speed=ignore_link_speed,
            ignore_gpu_link_speed=ignore_gpu_link_speed,
            speed_ignore_bdfs=speed_ignore_bdfs,
        ):
            continue
        out[k] = rec[k]
    return out

def _pruned_for_compare(data, ignore_link_speed=False, ignore_gpu_link_speed=False):
    if isinstance(data, list):
        speed_ignore_bdfs = _bdfs_eligible_for_gpu_speed_ignore(data) if ignore_gpu_link_speed else None
        records = [
            _pruned_record(
                r,
                ignore_link_speed=ignore_link_speed,
                ignore_gpu_link_speed=ignore_gpu_link_speed,
                speed_ignore_bdfs=speed_ignore_bdfs,
            )
            for r in data
        ]
        def sort_key(r):
            switchid = r.get("switchid")
            try:
                switchid = int(switchid)
            except (TypeError, ValueError):
                switchid = 10**9
            return (switchid, r.get("device_bdf") or "", r.get("type") or "", r.get("device_id") or "")
        return sorted(records, key=sort_key)
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            if _is_summary_key(k):
                out[k] = v
        if "error_info" in data and isinstance(data["error_info"], list):
            out["error_info"] = data["error_info"]
        return out
    return data

def _record_children(rec):
    children = (rec or {}).get("children") if isinstance(rec, dict) else None
    if isinstance(children, (list, tuple)):
        return [str(x) for x in children if x]
    return []


def _is_switch_internal_port(dev_type):
    """USP/DSP and switch-internal downstream ports that own a subtree."""
    text = str(dev_type or "").strip().lower().replace("_", " ")
    text = " ".join(text.split())
    return text in ("usp", "dsp") or text.endswith(" idsp") or text.endswith("idsp")


def _std_parent_of(std_map):
    parent_of = {}
    for bdf, rec in (std_map or {}).items():
        if not bdf or not isinstance(rec, dict):
            continue
        parent = rec.get("parent") or ""
        if parent:
            parent_of[bdf] = parent
        for child in _record_children(rec):
            parent_of.setdefault(child, bdf)
    return parent_of


def lost_bdfs_covered_by_upstream(std_map, cur_map):
    """Lost BDFs implied by a missing USP/DSP, or by the Root Port of that USP.

    switchinfo walks from the USP. If the USP is gone, DSP/EP under it and the
    Root Port that was only collected as its parent are absent for the same
    reason. Report the highest missing switch port, and keep a lone EP/DSP loss
    when its upstream port is still present.
    """
    std_map = std_map or {}
    cur_map = cur_map or {}
    lost = {bdf for bdf in std_map if bdf and bdf not in cur_map}
    covered = set()
    if not lost:
        return covered
    parent_of = _std_parent_of(std_map)
    for bdf in lost:
        seen = set()
        anc = parent_of.get(bdf)
        while anc and anc not in seen:
            seen.add(anc)
            if anc in lost and _is_switch_internal_port((std_map.get(anc) or {}).get("type")):
                covered.add(bdf)
                break
            anc = parent_of.get(anc)
    for bdf in lost:
        rec = std_map.get(bdf) or {}
        if bdf in covered or not isinstance(rec, dict) or not _is_root_port_type(rec.get("type")):
            continue
        usp_children = [
            child for child in _record_children(rec)
            if _is_usp_type((std_map.get(child) or {}).get("type"))
        ]
        if not usp_children:
            usp_children = [
                ubdf for ubdf, urec in std_map.items()
                if isinstance(urec, dict)
                and _is_usp_type(urec.get("type"))
                and parent_of.get(ubdf) == bdf
            ]
        if usp_children and all(usp in lost for usp in usp_children):
            covered.add(bdf)
    return covered


def root_ports_without_usp(std_map, cur_map):
    """Root Ports whose baseline USP is absent from the current snapshot."""
    std_map = std_map or {}
    cur_map = cur_map or {}
    parent_of = _std_parent_of(std_map)
    skipped = set()
    for bdf, rec in std_map.items():
        if not isinstance(rec, dict) or not _is_root_port_type(rec.get("type")):
            continue
        usp_children = [
            child for child in _record_children(rec)
            if _is_usp_type((std_map.get(child) or {}).get("type"))
        ]
        if not usp_children:
            usp_children = [
                ubdf for ubdf, urec in std_map.items()
                if isinstance(urec, dict)
                and _is_usp_type(urec.get("type"))
                and parent_of.get(ubdf) == bdf
            ]
        if usp_children and all(usp not in cur_map for usp in usp_children):
            skipped.add(bdf)
    return skipped


def endpoint_loss_parent_folds(std_map, cur_map):
    """Parent ports whose children/lnksta diffs are caused by a lost downstream device.

    Returns ``(children_fold, link_fold)``:
    - children_fold: children mismatch is only BDFs that are themselves lost
    - link_fold: DSP with no remaining endpoint, or Root Port with no remaining
      USP, so speed/width downtrain is the consequence of the missing peer

    A DSP that is itself missing is not folded. An endpoint that is still
    present keeps its own link checks, and a sibling that remains keeps the
    parent DSP lnksta check. A USP stays checked when only a DSP under it is lost.
    """
    std_map = std_map or {}
    cur_map = cur_map or {}
    lost = {bdf for bdf in std_map if bdf and bdf not in cur_map}
    children_fold = set()
    link_fold = set()
    if not lost:
        return children_fold, link_fold

    for parent, parent_rec in std_map.items():
        if parent not in cur_map or not isinstance(parent_rec, dict):
            continue
        std_children = set(_record_children(parent_rec))
        cur_children = set(_record_children(cur_map.get(parent)))
        if not std_children or cur_children - std_children:
            continue
        missing = std_children - cur_children
        if not missing or missing - lost:
            continue
        children_fold.add(parent)
        remaining = [child for child in std_children if child in cur_map]
        if remaining or cur_children:
            continue
        if _is_dsp_type(parent_rec.get("type")) or _is_root_port_type(parent_rec.get("type")):
            link_fold.add(parent)
    return children_fold, link_fold


def compare_switchinfo_files(std_path, cur_path, ignore_link_speed=False, ignore_gpu_link_speed=False):
    std_raw = read_data_file(std_path)
    cur_raw = read_data_file(cur_path)
    std_pruned = _pruned_for_compare(std_raw, ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed)
    cur_pruned = _pruned_for_compare(cur_raw, ignore_link_speed=ignore_link_speed, ignore_gpu_link_speed=ignore_gpu_link_speed)
    if std_pruned == cur_pruned:
        return ("IDENTICAL", [])
    diff_keys = set()
    if isinstance(std_pruned, list) and isinstance(cur_pruned, list):
        std_map = {r.get("device_bdf"): r for r in std_pruned}
        cur_map = {r.get("device_bdf"): r for r in cur_pruned}
        for bdf in set(std_map.keys()) | set(cur_map.keys()):
            if std_map.get(bdf) != cur_map.get(bdf):
                diff_keys.add(f"bdf:{bdf}")
                d1 = std_map.get(bdf) or {}
                d2 = cur_map.get(bdf) or {}
                for fk in set(d1.keys()) | set(d2.keys()):
                    if d1.get(fk) != d2.get(fk):
                        diff_keys.add(fk)
    elif isinstance(std_pruned, dict) and isinstance(cur_pruned, dict):
        for k in set(std_pruned.keys()) | set(cur_pruned.keys()):
            if std_pruned.get(k) != cur_pruned.get(k):
                diff_keys.add(k)
    else:
        diff_keys.add("$type")
    return ("DIFF", sorted(diff_keys))

device = namedtuple('device', ['device_bdf', 'device_id', 'vendor_id', 'type', 'class_code',
                               'cap_speed', 'cap_width', 'current_speed', 'current_width', 'driver', 'slot', 'switchid',
                               'devsta', 'uesta', 'cesta', 'parent', 'children',
                               'cfg_vendor_id', 'cfg_device_id', 'header_type'])

class PCIEUtils:
    def __init__(self, logger, mode='local', ip='192.168.10.67', username='root', password='1', port=22):
        self.logger = logger
        self.mode = mode
        self.ip = ip
        self.username = username
        self.password = password
        self.port = port

    def callcmd(self, command, timeout=120, retry=3, ignore=False):
        # if self.mode == 'local':
        return callcmd(self.logger, command, timeout=timeout, retry=retry, ignore=ignore)
        # else:
            # return remote_cmd(self.logger, command, ip=self.ip, username=self.username, password=self.password, port=self.port, real_time_output=False, save_path=None, save_mode="w", encoding="utf-8", retry_times=3, get_pty=False)

    def get_vendor_deviceid(self, bdf):
        vendor_id, device_id = '', ''
        ret, msg = self.callcmd(f"cat {syspath}{bdf}/vendor")
        if ret:
            vendor_id = msg.strip().lower()
            if vendor_id.startswith('0x'):
                vendor_id = vendor_id[2:]
        else:
            self.logger.error(f"no vendor id found, detail is {msg}")

        ret, msg = self.callcmd(f"cat {syspath}{bdf}/device")
        if ret:
            device_id = msg.strip().lower()
            if device_id.startswith('0x'):
                device_id = device_id[2:]
        else:
            self.logger.error(f"no device id found, detail is {msg}")
        return f"{vendor_id}", f"{device_id}"

    def read_live_config(self, bdf):
        """Read vendor, device and header type from the live config space.

        sysfs vendor/device stay cached from enumeration. A dead endpoint can
        still show the old IDs there while config reads back as ff.
        """
        path = os.path.join(syspath, bdf, "config")
        try:
            data = _read_config_bytes_timed(path, 16, timeout_s=5.0)
        except Exception as e:
            self.logger.error("read live config failed for %s: %s", bdf, e)
            return "", "", ""
        if len(data) < 16:
            self.logger.error("live config too short for %s: %s", bdf, len(data))
            return "", "", ""
        vendor = "%04x" % (data[0] | (data[1] << 8))
        device_id = "%04x" % (data[2] | (data[3] << 8))
        header = "%02x" % data[14]
        return vendor, device_id, header

    def get_parent_device(self, bdf):
        ret, msg = self.callcmd(
            f"ls -d /sys/bus/pci/devices/*/{bdf}/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{2}}' | awk -F/ '{{print $((NF-2))}}'"
        )
        if 'No such file or directory' in msg:
            msg = ''
        else:
            msg = msg.strip()
        return msg

    def get_children_device(self, bdf):
        ret, msg = self.callcmd(
            f"ls -d /sys/bus/pci/devices/{bdf}/*/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{2}}' | awk -F/ '{{print $((NF-1))}}'"
        )
        if 'No such file or directory' in msg:
            msg = []
        else:
            msg = msg.strip().split()
        return msg

    def get_speed_width(self, bdf):
        cap_speed, cap_width, cur_speed, cur_width = '', '', '', ''
        ret_cap, lnkcap = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x0c.l")
        ret_sta, lnksta = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x12.w")
        cap_text = (lnkcap or "").strip().lower().replace("0x", "")
        sta_text = (lnksta or "").strip().lower().replace("0x", "")
        unread = (
            not (ret_cap and ret_sta)
            or not cap_text
            or not sta_text
            or set(cap_text) <= set("f")
            or set(sta_text) <= set("f")
        )
        if unread:
            self.logger.error(f"get speed/width failed for {bdf}")
        else:
            cap_speed_code = int(lnkcap.strip(), 16) & 0xF
            cap_width_code = (int(lnkcap.strip(), 16) >> 4) & 0x3F
            cur_speed_code = int(lnksta.strip(), 16) & 0xF
            cur_width_code = (int(lnksta.strip(), 16) >> 4) & 0x3F
            speed_map = {1: '2.5GT/s', 2: '5GT/s', 3: '8GT/s', 4: '16GT/s', 5: '32GT/s', 6: '64.0GT/s'}
            cap_speed = speed_map.get(cap_speed_code, f'Gen{cap_speed_code}')
            cur_speed = speed_map.get(cur_speed_code, f'Gen{cur_speed_code}')
            cap_width = f"x{cap_width_code}"
            cur_width = f"x{cur_width_code}"
        return [cap_speed, cap_width, cur_speed, cur_width]

    def get_driver(self, bdf):
        driver_file = os.path.join(f'{syspath}', f'{bdf}', 'driver')
        exists, _exists_msg = self.callcmd("test -e %s" % driver_file, timeout=5, retry=1)
        if exists:
            # ret, msg = self.callcmd(f"readlink {syspath}{bdf}/driver")
            ret, msg = self.callcmd(f"readlink {driver_file}", timeout=5, retry=1)
            if ret:
                msg = msg.strip().split('/')[-1]
                if msg:
                    return msg
        devtype = self.check_bdf_type(bdf)
        # switchid = self.get_switchid(bdf)
        self.logger.warning(f"no driver found for {bdf}, devtype is {devtype}")
        return ''

    def check_bdf_type(self, bdf):
        ret, msg = self.callcmd(f"echo $(( (0x$(setpci -s {bdf} CAP_EXP+2.w) >> 4) & 0xF ))")
        if ret:
            if msg.strip() == '0':
                return self.check_iep_type(bdf)
            elif msg.strip() == '1':
                return 'Legacy PCIe Endpoint'
            elif msg.strip() == '6':
                child_bdf = self.get_children_device(bdf)
                if child_bdf:
                    child_type = self.check_iep_type(child_bdf[0])
                    iep_list = ['MEP', 'DMA', 'NTB']
                    if child_type in iep_list:
                        return ['MEP_IDSP', 'DMA_IDSP', 'NTB_IDSP'][iep_list.index(child_type)]             
                return 'DSP'
            elif msg.strip() == '5':
                return 'USP'
            elif msg.strip() == '4':
                return 'Root Port'
        return None

    def check_iep_type(self, bdf):
        # 检查IEP的类型
        vendor_id, device_id = self.get_vendor_deviceid(bdf)    
        Type = 'EP'
        if f'{vendor_id}:{device_id}' == dma_vd:
            Type = 'DMA'
        elif f'{vendor_id}:{device_id}' == mep_vd:
            Type = 'MEP'
        elif f'{vendor_id}:{device_id}' == ntb_vd:
            Type = 'NTB'
        elif f'{vendor_id}:{device_id}' == iep_vd:
            subvid, subdid = self.get_subsys_vendor_deviceid(bdf)
            if f'{subvid}:{subdid}' == dma_sub_vd:
                Type = 'DMA'
            if f'{subvid}:{subdid}' == mep_sub_vd:
                Type = 'MEP'
            if f'{subvid}:{subdid}' == ntb_sub_vd:
                Type = 'NTB'
        return Type

    def get_subsys_vendor_deviceid(self, bdf):
        vendor_id, device_id = '', ''
        ret, msg = self.callcmd(f"cat {syspath}{bdf}/subsystem_vendor")
        if ret:
            vendor_id = msg.strip().lower()
            if vendor_id.startswith('0x'):
                vendor_id = vendor_id[2:]
        else:
            self.logger.error(f"no vendor id found, detail is {msg}")

        ret, msg = self.callcmd(f"cat {syspath}{bdf}/subsystem_device")
        if ret:
            device_id = msg.strip().lower()
            if device_id.startswith('0x'):
                device_id = device_id[2:]
        else:
            self.logger.error(f"no device id found, detail is {msg}")
        return f"{vendor_id}", f"{device_id}"

    def get_dmidecode_slots(self):
        slotmap = {}
        try:
            ret, dmiout = self.callcmd("dmidecode -t slot")
            # dmiout = dmiout.decode("utf-8")
            slots = []
            slot = None
            for line in dmiout.splitlines():
                line = line.strip()
                if line == "System Slot Information":
                    slot = {}
                if ": " in line:
                    k, v = line.split(": ", 1)
                    slot[k] = v
                if slot and not line:
                    slots.append(slot)
                    slot = {}
            if slot and not line:
                slots.append(slot)
            for slot in slots:
                try:
                    addr = slot["Bus Address"].lower()
                    slotmap[addr] = {
                        "designation": slot["Designation"],
                        "type": slot["Type"],
                    }
                except KeyError:
                    # skip
                    pass
        except Exception:
            pass
        return slotmap

    def get_classcode(self, bdf):
        devicepath = os.path.join(f'{syspath}', f'{bdf}', 'class')
        ret, classcode = self.callcmd(f"cat {devicepath}")
        if ret:
            classcode = classcode.strip()
        return classcode

    def get_aer_devsta(self, bdf):
        ret_devsta, devsta = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x0a.w")
        ret_ue, uesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x04.l")
        ret_ce, cesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x10.l")
        if not ret_ue:
            uesta = 'aer cap not found'
        if not ret_ce:
            cesta = 'aer cap not found'
        return {
            'DevSta': parse_devsta(devsta.strip()),
            'UESta': parse_uesta(uesta.strip()),
            'CESta': parse_cesta(cesta.strip()),
        }

    def check_error(self, bdf):
        ret_devsta, devsta = self.callcmd(f"setpci -s {bdf} CAP_EXP+0x0a.w")
        ret_ue, uesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x04.l")
        ret_ce, cesta = self.callcmd(f"setpci -s {bdf} ECAP_AER+0x10.l")
        if not ret_ue:
            uesta = 'aer cap not found'
        if not ret_ce:
            cesta = 'aer cap not found'
        return {
            'DevSta': parse_devsta(devsta.strip()),
            'UESta': parse_uesta(uesta.strip()),
            'CESta': parse_cesta(cesta.strip()),
        }

    def get_device(self, bdf, switchid):
        vendor_id, device_id = self.get_vendor_deviceid(bdf)
        cfg_vendor_id, cfg_device_id, header_type = self.read_live_config(bdf)
        class_code = self.get_classcode(bdf)
        time.sleep(.1)
        cap_speed, cap_width, current_speed, current_width = self.get_speed_width(bdf)
        parent = self.get_parent_device(bdf)
        children = self.get_children_device(bdf)
        Type = self.check_bdf_type(bdf)

        # 采集阶段只按「本端 cap」提示；最终判定用链路两端 min-cap（见 audit）。
        # 本端 cap 高于对端时 current 低于本端 cap 是正常的，故一律 WARNING，不在此处 ERROR。
        if cap_speed != current_speed:
            self.logger.warning(
                f"sw-{switchid}:{Type}:{bdf} speed not match own cap "
                f"(final judge uses link min-cap), "
                f"cap_speed: {cap_speed}, current_speed: {current_speed}"
            )
        if cap_width != current_width:
            self.logger.warning(
                f"sw-{switchid}:{Type}:{bdf} width not match own cap "
                f"(final judge uses link min-cap), "
                f"cap_width: {cap_width}, current_width: {current_width}"
            )
        driver = self.get_driver(bdf)
        slots = self.get_dmidecode_slots()
        slot = slots.get(bdf, '')
        if slot:
            slot = slot['designation']
        errorsta = self.get_aer_devsta(bdf)
        devsta = errorsta['DevSta']
        cesta = errorsta['CESta']
        uesta = errorsta['UESta']
        switchid = switchid

        return device(bdf, device_id, vendor_id, Type, class_code, cap_speed,
                    cap_width, current_speed, current_width, driver, slot, switchid, devsta, uesta, cesta, parent, children,
                    cfg_vendor_id, cfg_device_id, header_type)

    def get_all_device(self, bdf):
        """
        :param bdf: usp bdf
        :return:
        """
        ret, dsp = self.callcmd(
                        f"ls -d /sys/bus/pci/devices/{bdf}/*/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{2}}' | awk "
                        f"-F/ '{{print $((NF-1))}}'")
        if 'No such file or directory' in dsp:
            dsp = []
        else:
            dsp = dsp.strip().split()

        ret, ep = self.callcmd(
                        f"ls -d /sys/bus/pci/devices/{bdf}/*/*/ | egrep '(([0-9a-f]+:)+[0-9a-f]{{2}}.[0-7]/){{3}}' | "
                        f"awk -F/ '{{print $((NF-1))}}'")
        if 'No such file or directory' in ep:
            ep = []
        else:
            ep = ep.strip().split()

        return [bdf, dsp, ep]


    def check_bdf_type_from_file(self, bdf, filename):
        switchinfo = read_data_file(filename)
        device = next((d for d in switchinfo if d.get('device_bdf') == bdf), None)
        if device is None:
            self.logger.error(f"{bdf} not found in {filename}")
            return 'unknown'
        else:
            return device.get('type')

    def get_device_info(self, ep, switchid, q):
        # logger = logging.getLogger(logger_name) if isinstance(logger_name, str) else logger_name
        # devtype = check_bdf_type(ep)
        device = self.get_device(ep, switchid)
        if device:
            q.put(device)
        else:
            q.put(None)

    def get_switch_info(self):
        devices = []
        ret, msg = self.callcmd(f"lspci -Dnd {switch_vendorid}: | awk '{{if($2==\"0604:\")print $1}}'")
        if ret:
            switchinfo = msg.strip().split('\n')
        else:
            raise RuntimeError(f"lspci query failed: {msg}")
        usplist = []
        for dev in switchinfo:
            devtype = self.check_bdf_type(dev)
            if devtype == 'USP':
                usplist.append(dev)
        usplist = sorted(usplist)
        if len(usplist) == 0:
            raise RuntimeError(f"no switch upstream port found for vendor {switch_vendorid}")
        # 双上行：两 USP 同属一片 SW。有 port_bdf 时用 diagnostics Index；否则保持一 USP 一号。
        try:
            from .switchinfo_usp_map import load_usp_switch_map, normalize_bdf as _norm_usp_bdf
        except ImportError:
            from switchinfo_usp_map import load_usp_switch_map, normalize_bdf as _norm_usp_bdf  # type: ignore
        usp_to_idx = load_usp_switch_map()
        if usp_to_idx:
            chips = sorted(set(usp_to_idx.values()))
            self.logger.info(
                "USP→switch_index from port_bdf: usps=%s chips=%s map=%s",
                len(usp_to_idx),
                chips,
                {k: usp_to_idx[k] for k in sorted(usp_to_idx)},
            )
        else:
            self.logger.info(
                "port_bdf USP map absent; switchid=USP ordinal (single-uplink compatible)"
            )
        processes = []
        q = Queue()
        for usp in usplist:
            nb = _norm_usp_bdf(usp)
            if usp_to_idx and nb in usp_to_idx:
                switchid = int(usp_to_idx[nb])
            elif usp_to_idx:
                # 未进 map 的 USP：挂到末尾新号，避免与 diagnostics Index 撞车
                switchid = max(usp_to_idx.values()) + 1 + usplist.index(usp)
                self.logger.warning(
                    "USP %s not in port_bdf map; fallback switchid=%s", usp, switchid
                )
            else:
                switchid = usplist.index(usp)
            uspbdf, dspbdf_list, epbdf_list = self.get_all_device(usp)
            devices.append(self.get_device(usp, switchid))
            # add by sun 20260108
            rpbdf = self.get_parent_device(uspbdf)
            devices.insert(-1, self.get_device(rpbdf, switchid))
            # end add by sun 20260108
            processes += [Process(target=self.get_device_info, args=(ep, switchid, q)) for ep in epbdf_list]
            processes += [Process(target=self.get_device_info, args=(dsp, switchid, q)) for dsp in dspbdf_list]
        for p in processes:
            p.start()
        process_copy = processes[:]
        deadline = time.time() + 600.0
        while True:
            alive = False
            for p in process_copy[:]:
                if p.is_alive():
                    alive = True
                else:
                    process_copy.remove(p)
            while not q.empty():
                d = q.get()
                if d:
                    devices.append(d)
            if not alive and len(process_copy) == 0:
                for p in processes:
                    p.join(timeout=1)
                while True:
                    try:
                        d = q.get(timeout=0.2)
                    except Exception:
                        break
                    if d:
                        devices.append(d)
                break
            if time.time() >= deadline:
                for p in process_copy:
                    try:
                        p.terminate()
                    except Exception:
                        pass
                raise RuntimeError("switchinfo collect workers timed out after 600s")
            time.sleep(0.05)
        return devices
    
    def check_aer_ce(self, switchid, aer, errortype, devicetype, bdf, skip_error='AdvNonFatalErr'):
        # Informational '+' bits that are not failures:
        #   AdvNonFatalErr (CESta advisory), AuxPwr (DevSta: aux power detected).
        if isinstance(skip_error, (list, tuple, set)):
            skip_flags = set(skip_error)
        else:
            skip_flags = {skip_error} if skip_error else set()
        skip_flags.add("AuxPwr")
        err_msg = ''
        fail_status = 0
        found_other_flags = []
        found_cmpltto = False
        for v in aer[:]:
            if not v.endswith('+'):
                aer.remove(v)
                continue
            flag_name = v[:-1]
            if flag_name == 'CmpltTO':
                found_cmpltto = True
                continue
            if flag_name in skip_flags:
                aer.remove(v)
                continue
            found_other_flags.append(v)
        if found_cmpltto:
            fail_status |= 64
        if found_other_flags:
            # DevSta → bit 128; CESta/UESta non-CmpltTO → bit 16
            if str(errortype).lower() == "devsta":
                fail_status |= 128
            else:
                fail_status |= 16
        if fail_status != 0:
            label = _STA_LABELS.get(str(errortype).lower(), errortype)
            # DevSta-only: warn (environments currently noisy); CE/CmpltTO stay errors.
            is_devsta_only = (fail_status & ~128) == 0 and (fail_status & 128)
            err_msg = (
                f"sw-{switchid}:{devicetype}:{bdf} {label} check "
                f"{'warning' if is_devsta_only else 'failed'}, "
                f"found: {aer}"
            )
            if is_devsta_only:
                self.logger.warning(err_msg)
            else:
                self.logger.error(err_msg)
        return fail_status, err_msg

    def check_switchinfo(self, switch_std, switch_cur, devsta_index=False, ce_index=False, ue_index=False, ignore_mep_driver=False, ignore_link_speed=False, ignore_gpu_link_speed=False):
        '''
        check switch info
        :param switch_std: standard switch info filename
        :param switch_cur: current switch info filename
        :param devsta_index: check devsta index
        :param ce_index: check ce index
        :param ue_index: check ue index
        :param ignore_mep_driver: skip driver check for MEP devices
        :param ignore_link_speed: skip current_speed vs baseline for all devices (width still checked)
        :param ignore_gpu_link_speed: skip current_speed vs baseline for NVIDIA/AMD/Intel GPU link group (GPU+DSP+siblings); width still checked
        :return: True if switch info is correct, False otherwise
        '''
        switchinfo_std = read_data_file(switch_std)
        switchinfo_cur = read_data_file(switch_cur)

        std_map = {d.get('device_bdf'): d for d in switchinfo_std}
        cur_map = {d.get('device_bdf'): d for d in switchinfo_cur}
        fail_status = 0
        # slots: lost / speed / width / driver / CESta / other / CmpltTO / DevSta
        error_info = [[] for _ in range(len(ERROR_INFO_SLOTS))]
        slot_other = ERROR_INFO_SLOTS["other_error"]
        slot_ce = ERROR_INFO_SLOTS["ce_error"]
        slot_devsta = ERROR_INFO_SLOTS["devsta_error"]
        slot_cmpltto = ERROR_INFO_SLOTS["aer_cmpltto"]
        slot_driver = ERROR_INFO_SLOTS["driver_lost_or_mismatch"]
        slot_speed = ERROR_INFO_SLOTS["current_speed_not_match_cap_speed"]
        slot_width = ERROR_INFO_SLOTS["current_width_not_match_cap_width"]
        speed_ignore_bdfs = None
        if ignore_gpu_link_speed:
            speed_ignore_bdfs = (
                _bdfs_eligible_for_gpu_speed_ignore(switchinfo_cur)
                | _bdfs_eligible_for_gpu_speed_ignore(switchinfo_std)
            )
        # 绝对 min-cap：USP/RP 始终查 speed+width；DSP/EP 也查，但 GPU ignore 可跳过 speed
        # USP 已不在时，Root Port 掉速/掉 lane 是掉 SW 的连带结果，不单独硬判。
        skip_rp = root_ports_without_usp(std_map, cur_map)
        audit_cur = [
            rec for rec in switchinfo_cur
            if not (isinstance(rec, dict) and rec.get("device_bdf") in skip_rp)
        ]
        abs_fail, abs_speed, abs_width = audit_critical_upstream_links(
            audit_cur,
            logger=self.logger,
            ignore_link_speed=bool(ignore_link_speed),
            ignore_gpu_link_speed=bool(ignore_gpu_link_speed),
            speed_ignore_bdfs=speed_ignore_bdfs,
        )
        if abs_fail:
            fail_status |= abs_fail
            error_info[slot_speed].extend(abs_speed)
            error_info[slot_width].extend(abs_width)
        all_keys = set(std_map.keys()) | set(cur_map.keys())
        covered_lost = lost_bdfs_covered_by_upstream(std_map, cur_map)
        children_fold, link_fold = endpoint_loss_parent_folds(std_map, cur_map)
        for bdf in sorted(all_keys):
            d_std = std_map.get(bdf)
            d_cur = cur_map.get(bdf)
            devicetype = self.check_bdf_type(bdf)
            switchid = d_std.get('switchid') if d_std is not None else None
            if d_cur is None or d_std is None:
                filename, config_type = (switch_cur, 'standard') if d_cur else (switch_std, 'current')
                devicetype = self.check_bdf_type_from_file(bdf, filename)
                if d_cur is None and bdf in covered_lost:
                    self.logger.info(
                        f"sw-{switchid}:{devicetype}:{bdf} absent because upstream "
                        f"switch port lost; kept with that USP/DSP loss"
                    )
                    continue
                err_msg = f"sw-{switchid}:{devicetype}:{bdf} lost in {config_type} config"
                self.logger.error(err_msg)
                fail_status |= 1
                error_info[ERROR_INFO_SLOTS["switch_or_ep_lost"]].append(err_msg)
                continue

            ignore_driver_for_this_dev = bool(ignore_mep_driver and devicetype == 'MEP')
            skip_speed = _should_skip_link_field(
                d_cur if isinstance(d_cur, dict) else {},
                "current_speed",
                ignore_link_speed=ignore_link_speed,
                ignore_gpu_link_speed=ignore_gpu_link_speed,
                speed_ignore_bdfs=speed_ignore_bdfs,
            )
            keys_union = set(d_std.keys()) | set(d_cur.keys())
            for k in keys_union:
                v_std = d_std.get(k)
                v_cur = d_cur.get(k)
                if v_std != v_cur:
                    if k not in ['devsta', 'cesta', 'uesta']:
                        if k == 'driver' and ignore_driver_for_this_dev:
                            continue
                        # Relax current_speed only; current_width / cap_* always enforced.
                        if k in _SPEED_RELAXABLE_KEYS and skip_speed:
                            self.logger.warning(
                                f"sw-{switchid}:{devicetype}:{bdf}.{k} differs "
                                f"(std={v_std}, cur={v_cur}) but ignored by link-speed policy"
                            )
                            continue
                        # Lost USP/DSP/EP already recorded. Parent children and,
                        # when the peer is gone, DSP/RP lnksta then change; do
                        # not count those again as independent faults.
                        if k == "children" and bdf in children_fold:
                            self.logger.info(
                                f"sw-{switchid}:{devicetype}:{bdf}.children differs "
                                f"because downstream device lost (std={v_std}, cur={v_cur}); "
                                f"kept in switch_or_ep_lost"
                            )
                            continue
                        if k in ("current_speed", "current_width") and bdf in link_fold:
                            self.logger.info(
                                f"sw-{switchid}:{devicetype}:{bdf}.{k} differs "
                                f"after downstream loss (std={v_std}, cur={v_cur}); "
                                f"not counted separately"
                            )
                            continue
                        err_msg = f"sw-{switchid}:{devicetype}:{bdf}.{k} check failed, std is {v_std}, cur is {v_cur}"
                        self.logger.error(err_msg)
                        if k in ['current_speed', 'cap_speed']:
                            fail_status |= 2
                            error_info[ERROR_INFO_SLOTS["current_speed_not_match_cap_speed"]].append(err_msg)
                        elif k in ['current_width', 'cap_width']:
                            fail_status |= 4
                            error_info[ERROR_INFO_SLOTS["current_width_not_match_cap_width"]].append(err_msg)
                        elif k == 'driver':
                            fail_status |= 8
                            error_info[slot_driver].append(err_msg)
                        else:
                            fail_status |= 32
                            error_info[slot_other].append(err_msg)
                if (k == 'uesta' and ue_index) or (k == 'cesta' and ce_index) or (k == 'devsta' and devsta_index):
                    v_cur_l = (v_cur or "").split()
                    error_code, err_msg = self.check_aer_ce(switchid, v_cur_l, k, devicetype, bdf)
                    # CESta (and UESta non-CmpltTO) → ce_error; DevSta → warn-only (still recorded)
                    if error_code & 16:
                        fail_status |= 16
                        error_info[slot_ce].append(err_msg)
                    if error_code & 128:
                        # Record DevSta for Excel/summary; do not fail the iteration.
                        error_info[slot_devsta].append(err_msg)
                    if error_code & 64:
                        fail_status |= 64
                        error_info[slot_cmpltto].append(err_msg)
                    continue
                if k == 'driver' and devicetype == 'MEP':
                    if ignore_driver_for_this_dev:
                        continue
                    if v_cur == '':
                        err_msg = f"sw-{switchid}:{devicetype}:{bdf}.{k} lost driver"
                        self.logger.error(err_msg)
                        fail_status |= 8
                        error_info[slot_driver].append(err_msg)
                        continue

        if error_info[slot_devsta] and fail_status == 0:
            self.logger.warning(
                "DevSta issues recorded as warnings only (not counted as failure): %s",
                len(error_info[slot_devsta]),
            )
        if fail_status != 0:
            headline = summarize_min_cap_faults(
                error_info[slot_speed], error_info[slot_width], limit=3,
            )
            if headline:
                self.logger.error("switchinfo check failed reason: %s", headline)
            self.logger.error("switchinfo check -------------------------------------------------- [Failed]")
            return fail_status, error_info
        else:
            self.logger.info("switchinfo check -------------------------------------------------- [Passed]")
            return 0, error_info


def switchinfo_script_pairs(local_dir):
    """两条部署路径共用的脚本；SSH 和串口等附加文件由调用方选择。"""
    names = ("switchinfo.py", "switchinfo_links.py", "switchinfo_records.py", "switchinfo_usp_map.py")
    return [(os.path.join(local_dir, name), "/home/" + name) for name in names]


def remote_get_check_switchinfo(logger, host, username, password, vendor="205e", save_file="switchinfo.json", retry_times=1, devsta_index=1, ce_index=1, ue_index=0, check_info=1, ignore_mep_driver=0, ignore_link_speed=0, ignore_gpu_link_speed=1, download_local_path=None):
    client = ssh_client(logger, host, username, password)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    payload = [
        *switchinfo_script_pairs(""),
        ("ssh.py", "/home/ssh.py"),
        ("ssh_ops.py", "/home/ssh_ops.py"),
        # Compat shims (older remote scripts / flat imports).
        ("local_client.py", "/home/local_client.py"),
        ("remote_client.py", "/home/remote_client.py"),
        ("filemanager.py", "/home/filemanager.py"),
        ("logger.py", "/home/logger.py"),
    ]
    for local_name, remote_path in payload:
        local_path = os.path.join(base_dir, local_name)
        if not os.path.exists(local_path):
            raise FileNotFoundError(local_path)
        client.upload_file(local_path, remote_path)
    extra = ""
    if ignore_mep_driver:
        extra += " --ignore-mep-driver 1"
    if ignore_link_speed:
        extra += " --ignore-link-speed 1"
    if ignore_gpu_link_speed:
        extra += " --ignore-gpu-link-speed 1"
    ret, errlog = client.execute_command(f"cd /home;python3 /home/switchinfo.py --switch-vendor {vendor} --save-file {save_file} --devsta-index {devsta_index} --ce-index {ce_index} --ue-index {ue_index} --check-info {check_info}{extra}", real_time_output=True, retry_times=retry_times, timeout=900)
    ret = normalize_remote_rc(ret)
    if isinstance(download_local_path, str) and download_local_path:
        remote_switchinfo = f"/home/{save_file}"
        try:
            client.download_file(remote_switchinfo, download_local_path)
        except Exception as e:
            logger.error(f"download switchinfo ({remote_switchinfo} -> {download_local_path}) failed: {e}")
    return ret

def wake_idle_gpu_links(logger=None):
    """Bring idle GPU links out of Gen1 before judging width."""
    cmd = (
        "command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; "
        "command -v rocm-smi >/dev/null 2>&1 && rocm-smi -i >/dev/null 2>&1; true"
    )
    try:
        import subprocess
        subprocess.run(cmd, shell=True, timeout=30, check=False)
    except Exception as e:
        if logger:
            logger.warning("唤醒 PCIe 链路失败(继续检查): %s", e)


def local_liveness_probe(logger, std_path="/home/switchinfo_std.json"):
    """Check baseline live-link BDFs without a full switchinfo collect.

    Idle Gen1 speed is not a liveness failure. Width and live config are.
    """
    from_links = liveness_probe_bdfs
    wake_idle_gpu_links(logger)
    try:
        rows = read_data_file(std_path)
    except Exception as e:
        logger.error("liveness probe cannot read %s: %s", std_path, e)
        return 1
    if not isinstance(rows, list) or not rows:
        logger.error("liveness probe baseline empty: %s", std_path)
        return 1
    reasons = []
    sw = PCIEUtils(logger, mode="local")
    for bdf in from_links(rows):
        sys_dir = os.path.join(syspath, bdf)
        try:
            present = _sysfs_dir_exists_timed(sys_dir)
        except TimeoutError:
            reasons.append("%s sysfs 探测超时" % bdf)
            continue
        if not present:
            reasons.append("%s 已不在设备树上" % bdf)
            continue
        cfg_vendor, cfg_device, header = sw.read_live_config(bdf)
        if live_config_unread(cfg_vendor, cfg_device, header):
            reasons.append(
                "%s 配置空间未读到 (cfg_vendor=%s cfg_device=%s header=%s)"
                % (bdf, cfg_vendor or "-", cfg_device or "-", header or "-")
            )
            continue
        if live_config_unusable(cfg_vendor, cfg_device, header):
            reasons.append(
                "%s 配置空间不可用 (cfg_vendor=%s cfg_device=%s header=%s)"
                % (bdf, cfg_vendor or "-", cfg_device or "-", header or "-")
            )
            continue
        _cap_s, _cap_w, _cur_s, cur_w = sw.get_speed_width(bdf)
        if not cur_w or _width_lanes(cur_w) <= 0:
            reasons.append("%s 链路不可用 (current_width=%s)" % (bdf, cur_w or "未读到"))
    if reasons:
        for msg in reasons:
            logger.error("liveness: %s", msg)
        return 1
    logger.info("liveness probe OK (%s ports)", len(from_links(rows)))
    return 0


def remote_liveness_probe(logger, host, username, password):
    client = ssh_client(logger, host, username, password)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    payload = [
        *switchinfo_script_pairs(""),
        ("ssh.py", "/home/ssh.py"),
        ("ssh_ops.py", "/home/ssh_ops.py"),
        ("local_client.py", "/home/local_client.py"),
        ("remote_client.py", "/home/remote_client.py"),
        ("filemanager.py", "/home/filemanager.py"),
        ("logger.py", "/home/logger.py"),
    ]
    for local_name, remote_path in payload:
        local_path = os.path.join(base_dir, local_name)
        if not os.path.exists(local_path):
            raise FileNotFoundError(local_path)
        client.upload_file(local_path, remote_path)
    ret, _errlog = client.execute_command(
        "cd /home; python3 /home/switchinfo.py --liveness",
        real_time_output=True, retry_times=1, timeout=300,
    )
    return normalize_remote_rc(ret)


def _drop_file(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def switch_not_found_error_info(message):
    """Named error_info for a collect that never saw a switch upstream port."""
    ei = {name: [] for name in ERROR_INFO_SLOTS}
    ei["switch_or_ep_lost"] = [str(message)]
    return ei


def local_get_check_switchinfo(logger, vendor="205e", save_file="switchinfo.json", devsta_index=1, ce_index=1, ue_index=0, check_info=1, ignore_mep_driver=0, ignore_link_speed=0, ignore_gpu_link_speed=1):
    global switch_vendorid
    switch_vendorid = vendor
    # Drop the previous round's files first. A crashed collect must not be
    # classified from a leftover DevSta-only error_info.json, and must not
    # download the previous round's switchinfo.json as if it were this round.
    _drop_file("error_info.json")
    cur_path = f"/home/{save_file}"
    _drop_file(cur_path)
    sw_instance = PCIEUtils(logger, mode='local')
    try:
        switchinfo = sort_switchinfo_records(sw_instance.get_switch_info())
    except RuntimeError as exc:
        logger.error("%s", exc)
        save_data_file(switch_not_found_error_info(exc), "error_info.json")
        return 1
    save_data_file(switchinfo, cur_path)

    # 基线采集（check_info=0）也要拦绝对 min-cap 异常，否则坏快照会污染 std。
    abs_fail, abs_speed, abs_width = audit_critical_upstream_links(
        switchinfo,
        logger=logger,
        ignore_link_speed=bool(ignore_link_speed),
        ignore_gpu_link_speed=bool(ignore_gpu_link_speed),
    )
    unusable = unusable_snapshot_reasons(switchinfo)
    if not check_info:
        if abs_fail or unusable:
            ei = {name: [] for name in ERROR_INFO_SLOTS}
            ei["current_speed_not_match_cap_speed"] = list(abs_speed)
            ei["current_width_not_match_cap_width"] = list(abs_width)
            if unusable:
                ei["switch_or_ep_lost"] = list(unusable)
            save_data_file(ei, "error_info.json")
            headline = summarize_min_cap_faults(ei, limit=3)
            if unusable:
                logger.error(
                    "switchinfo baseline rejected: device on tree but unusable%s",
                    (" — " + headline) if headline else "",
                )
            else:
                logger.error(
                    "switchinfo baseline rejected: min-cap%s",
                    (" — " + headline) if headline else "",
                )
            for msg in list(unusable) + list(abs_speed) + list(abs_width):
                logger.error("  link fault: %s", msg)
            fail = abs_fail or 1
            if unusable:
                fail |= 1
            return normalize_remote_rc(fail)
    
    if check_info:
        # Baseline must already exist. Never seed/overwrite during check_info=1 —
        # seeding from the current snapshot caused false IDENTICAL/pass after reboot.
        std_path = "/home/switchinfo_std.json"
        cur_path = f"/home/{save_file}"
        if not os.path.exists(std_path):
            logger.error(f"{std_path} missing; refuse to seed baseline during check")
            return 1
        ret, error_info = sw_instance.check_switchinfo(
            std_path, cur_path,
            devsta_index=bool(devsta_index), ce_index=bool(ce_index),
            ue_index=bool(ue_index), ignore_mep_driver=bool(ignore_mep_driver),
            ignore_link_speed=bool(ignore_link_speed),
            ignore_gpu_link_speed=bool(ignore_gpu_link_speed),
        )
        if os.path.exists("error_info.json"):
            os.remove("error_info.json")
        ei_dict = error_info_list_to_dict(error_info)
        if not isinstance(ei_dict, dict):
            ei_dict = {name: [] for name in ERROR_INFO_SLOTS}
        if unusable:
            lost = list(ei_dict.get("switch_or_ep_lost") or [])
            lost.extend(unusable)
            ei_dict["switch_or_ep_lost"] = lost
            ret = normalize_remote_rc(ret)
            if ret == 0:
                ret = 1
            for msg in unusable:
                logger.error("  link fault: %s", msg)
        # Persist on hard fail, or when warn-only slots (e.g. DevSta) have content.
        has_recorded = isinstance(ei_dict, dict) and any(ei_dict.get(k) for k in ei_dict)
        if ret != 0 or has_recorded:
            # Persist as named dict so controllers don't zip against ERROR_INFO_KEYS
            # (that list mixes host/boot/ipmi keys and mis-maps aer_cmpltto).
            save_data_file(ei_dict, "error_info.json")
        return normalize_remote_rc(ret)
    return 0

def main():
    parser = argparse.ArgumentParser(description="get switch info")
    parser.add_argument("host", nargs='?')
    parser.add_argument("username", nargs='?')
    parser.add_argument("password", nargs='?')
    parser.add_argument("--mode", choices=["remote", "local", "compare"], default="local")
    parser.add_argument("--compare", nargs=2, metavar=("STD_JSON", "CUR_JSON"), default=None,
                        help="compare two saved switchinfo json files (pruned), print IDENTICAL or DIFF <diff_keys>")
    parser.add_argument("--devsta-index", choices=[0, 1], default=1, type=int) # check DevSta (default on)
    parser.add_argument("--ce-index", choices=[0, 1], default=1, type=int) # check ce index
    parser.add_argument("--ue-index", choices=[0, 1], default=0, type=int) # check ue index
    parser.add_argument("--check-info", choices=[0, 1], default=1, type=int) # check switch info
    parser.add_argument("--ignore-mep-driver", choices=[0, 1], default=0, type=int) # ignore mep driver check
    parser.add_argument("--ignore-link-speed", choices=[0, 1], default=0, type=int,
                        help="skip current_speed vs baseline for all devices (current_width still checked)")
    parser.add_argument("--ignore-gpu-link-speed", choices=[0, 1], default=1, type=int,
                        help="skip current_speed vs baseline for NVIDIA/AMD/Intel GPU+parent DSP+siblings (default 1; width still checked)")
    parser.add_argument("--switch-vendor", default="205e")
    parser.add_argument("--save-file", default="switchinfo.json")
    parser.add_argument("--retry-times", default=1, type=int)
    parser.add_argument("--liveness", action="store_true",
                        help="check live config and width of baseline live-link ports")

    logger = logging.getLogger('main')
    parse_args = parser.parse_args()

    if parse_args.compare is not None:
        std_path, cur_path = parse_args.compare
        try:
            status, diff_keys = compare_switchinfo_files(
                std_path, cur_path,
                ignore_link_speed=bool(parse_args.ignore_link_speed),
                ignore_gpu_link_speed=bool(parse_args.ignore_gpu_link_speed),
            )
        except Exception as e:
            print(f"COMPARE_ERROR {type(e).__name__}: {e}")
            sys.exit(2)
        if status == "IDENTICAL":
            print("IDENTICAL")
        else:
            joined = ",".join(str(k) for k in diff_keys[:64])
            print(f"DIFF {joined}")
        health_reasons = snapshot_file_health_reasons(cur_path)
        if health_reasons:
            for msg in health_reasons:
                print("UNUSABLE %s" % msg)
            sys.exit(1)
        sys.exit(0 if status == "IDENTICAL" else 1)

    if parse_args.liveness:
        sys.exit(local_liveness_probe(logger))

    ret = 0
    if parse_args.mode == "remote":
        ret = remote_get_check_switchinfo(
            logger, parse_args.host, parse_args.username, parse_args.password,
            vendor=parse_args.switch_vendor, save_file=parse_args.save_file,
            retry_times=parse_args.retry_times, devsta_index=parse_args.devsta_index,
            ce_index=parse_args.ce_index, ue_index=parse_args.ue_index,
            check_info=parse_args.check_info, ignore_mep_driver=parse_args.ignore_mep_driver,
            ignore_link_speed=parse_args.ignore_link_speed,
            ignore_gpu_link_speed=parse_args.ignore_gpu_link_speed,
        )
    if parse_args.mode == "local":
        ret = local_get_check_switchinfo(
            logger, vendor=parse_args.switch_vendor, save_file=parse_args.save_file,
            devsta_index=parse_args.devsta_index, ce_index=parse_args.ce_index,
            ue_index=parse_args.ue_index, check_info=parse_args.check_info,
            ignore_mep_driver=parse_args.ignore_mep_driver,
            ignore_link_speed=parse_args.ignore_link_speed,
            ignore_gpu_link_speed=parse_args.ignore_gpu_link_speed,
        )
    sys.exit(normalize_remote_rc(ret))

if __name__ == '__main__':
    main()
