# 性能测试共用的软硬件配置。直接运行时把 JSON 写到参数指定的文件，并在标准输出打简表。
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys


def run(argv, timeout=8):
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout or ""


def read_text(path):
    text_path = str(path or "")
    if text_path.startswith("/sys/") or text_path.startswith("/proc/"):
        try:
            proc = subprocess.run(
                [sys.executable, "-c",
                 "import sys\n"
                 "sys.stdout.write(open(sys.argv[1], encoding='utf-8', errors='replace').read())",
                 text_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=5,
                text=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout or ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def first_line(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def os_release():
    info = {}
    for line in read_text("/etc/os-release").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        info[key] = value.strip().strip('"')
    return info.get("PRETTY_NAME") or info.get("NAME") or ""


def lscpu_map():
    info = {}
    for line in run(["lscpu"]).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        info[key.strip()] = value.strip()
    if not info.get("Model name") and not info.get("型号名称"):
        for line in read_text("/proc/cpuinfo").splitlines():
            if line.lower().startswith("model name") and ":" in line:
                info["Model name"] = line.split(":", 1)[1].strip()
                break
    return info


def memory_gib():
    for line in read_text("/proc/meminfo").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return round(int(parts[1]) / 1024.0 / 1024.0, 1)
    return None


def norm_bdf(bus):
    bus = (bus or "").strip().lower()
    if bus.startswith("00000000:"):
        bus = "0000:" + bus.split(":", 1)[1]
    elif bus and not bus.startswith("0000:") and bus.count(":") == 1:
        bus = "0000:" + bus
    return bus


def pci_link(bdf):
    base = "/sys/bus/pci/devices/" + bdf
    speed = read_text(base + "/current_link_speed").strip()
    width = read_text(base + "/current_link_width").strip()
    if width and not width.startswith("x"):
        width = "x" + width
    return speed, width


def _sysfs_child(script, path):
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout or ""


def _sysfs_realpath(path):
    return _sysfs_child(
        "import os,sys; sys.stdout.write(os.path.realpath(sys.argv[1]))",
        path,
    )


def _sysfs_exists(path):
    try:
        proc = subprocess.run(
            [sys.executable, "-c", "import os,sys; sys.exit(0 if os.path.exists(sys.argv[1]) else 1)", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _sysfs_names(path):
    text = _sysfs_child(
        "import os,sys\n"
        "for name in os.listdir(sys.argv[1]):\n"
        "    sys.stdout.write(name + '\\n')\n",
        path,
    )
    return [line for line in text.splitlines() if line]


def pci_driver(bdf):
    path = "/sys/bus/pci/devices/" + bdf + "/driver"
    real = _sysfs_realpath(path)
    if not real or real == path:
        return ""
    return os.path.basename(real)


def netdev_of(bdf):
    target = _sysfs_realpath("/sys/bus/pci/devices/" + bdf)
    if not target:
        return ""
    for name in _sysfs_names("/sys/class/net"):
        device = os.path.join("/sys/class/net", name, "device")
        if _sysfs_realpath(device) == target:
            return name
    return ""


def ethtool_info(iface):
    info = {}
    if not iface:
        return info
    for line in run(["ethtool", "-i", iface]).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        info[key.strip()] = value.strip()
    return info


def link_speed(iface):
    raw = read_text("/sys/class/net/" + iface + "/speed").strip()
    if not raw.lstrip("-").isdigit():
        return ""
    speed = int(raw)
    if speed <= 0:
        return ""
    if speed % 1000 == 0:
        return "%d Gb/s" % (speed // 1000)
    return "%d Mb/s" % speed


def collect_gpus():
    text = run([
        "nvidia-smi",
        "--query-gpu=index,name,driver_version,vbios_version,pci.bus_id,memory.total",
        "--format=csv,noheader",
    ])
    cuda = ""
    matched = re.search(r"CUDA Version:\s*([0-9.]+)", run(["nvidia-smi"], timeout=20))
    if matched:
        cuda = matched.group(1)
    cards = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 6:
            continue
        bdf = norm_bdf(parts[4])
        speed, width = pci_link(bdf)
        cards.append({
            "index": parts[0],
            "name": parts[1],
            "driver": parts[2],
            "vbios": parts[3],
            "bus": bdf,
            "memory": parts[5],
            "cuda": cuda,
            "link_speed": speed,
            "link_width": width,
        })
    if cards:
        return cards
    enflame = run(["efsmi"], timeout=20)
    for line in enflame.splitlines():
        line = line.strip()
        if not line:
            continue
        if "GCU" in line or "Enflame" in line or "Product" in line:
            cards.append({"name": line[:160]})
        if len(cards) >= 16:
            break
    return cards


def collect_nics():
    nics = []
    for line in run(["lspci", "-Dnn"]).splitlines():
        matched = re.match(
            r"^([0-9a-fA-F:.]+)\s+(Ethernet|InfiniBand|Network) controller \[02(?:00|07)\]:\s+(.+)$",
            line.strip(),
        )
        if not matched:
            continue
        bdf = norm_bdf(matched.group(1))
        if _sysfs_exists("/sys/bus/pci/devices/" + bdf + "/physfn"):
            continue
        iface = netdev_of(bdf)
        info = ethtool_info(iface)
        speed, width = pci_link(bdf)
        name = re.sub(r"\s+\[[0-9a-fA-F]{4}:[0-9a-fA-F]{4}\]", "", matched.group(3)).strip()
        nics.append({
            "bus": bdf,
            "kind": matched.group(2),
            "name": name,
            "iface": iface,
            "driver": info.get("driver") or pci_driver(bdf),
            "driver_version": info.get("version") or "",
            "firmware": info.get("firmware-version") or "",
            "speed": link_speed(iface) if iface else "",
            "link_speed": speed,
            "link_width": width,
        })
    return nics


def tool_line(path, argsets):
    for args in argsets:
        text = run([path] + args, timeout=5)
        for raw in text.splitlines():
            line = raw.strip()
            if line and not line.lower().startswith("usage"):
                return line[:160]
    return path


def which_tool(name):
    found = shutil.which(name)
    if found:
        return found
    patterns = {
        "nvbandwidth": [
            "/usr/local/bin/nvbandwidth",
            "/opt/nvbandwidth*/build/nvbandwidth",
            "/opt/nvbandwidth*/nvbandwidth",
            "/root/nvbandwidth*/nvbandwidth",
        ],
        "ib_write_bw": ["/usr/bin/ib_write_bw", "/usr/local/bin/ib_write_bw"],
    }
    for pattern in patterns.get(name, []):
        hits = sorted(glob.glob(pattern))
        if hits:
            return hits[-1]
    return ""


def collect_tools():
    probes = [
        ("nvidia-smi", [["--version"], ["-h"]]),
        ("nvcc", [["--version"]]),
        ("nvbandwidth", [["--version"], ["-v"]]),
        ("iperf3", [["--version"]]),
        ("sockperf", [["-v"], ["--version"]]),
        ("ib_write_bw", [["-V"], ["--version"]]),
        ("efsmi", [["--version"], ["-v"]]),
    ]
    tools = {}
    for name, argsets in probes:
        path = which_tool(name)
        if not path:
            continue
        tools[name] = tool_line(path, argsets)
    ofed = first_line(run(["ofed_info", "-s"])).rstrip(":")
    if ofed:
        tools["ofed"] = ofed[:160]
    return tools


def collect():
    cpu = lscpu_map()
    manufacturer = first_line(run(["dmidecode", "-s", "system-manufacturer"]))
    product = first_line(run(["dmidecode", "-s", "system-product-name"]))
    bios = first_line(run(["dmidecode", "-s", "bios-version"]))
    machine = " ".join(part for part in (manufacturer, product) if part and part.lower() != "to be filled by o.e.m.")
    return {
        "host": socket.gethostname(),
        "os": os_release(),
        "kernel": first_line(run(["uname", "-r"])),
        "arch": first_line(run(["uname", "-m"])),
        "product": machine,
        "bios": bios,
        "cpu": cpu.get("Model name") or cpu.get("型号名称") or "",
        "sockets": cpu.get("Socket(s)") or cpu.get("座") or "",
        "cores_per_socket": cpu.get("Core(s) per socket") or cpu.get("每个座的核数") or "",
        "threads": cpu.get("CPU(s)") or cpu.get("CPU") or "",
        "numa_nodes": cpu.get("NUMA node(s)") or cpu.get("NUMA 节点") or "",
        "memory_gib": memory_gib(),
        "gpus": collect_gpus(),
        "nics": collect_nics(),
        "tools": collect_tools(),
    }


def brief(data):
    lines = []
    host = " ".join(part for part in (data.get("host"), data.get("os"), data.get("kernel")) if part)
    if host:
        lines.append("主机 " + host)
    machine = " ".join(part for part in (
        data.get("product"),
        ("BIOS " + data["bios"]) if data.get("bios") else "",
    ) if part)
    if machine:
        lines.append("机型 " + machine)
    cpu_bits = [data.get("cpu") or ""]
    if data.get("sockets"):
        cpu_bits.append(str(data["sockets"]) + " 路")
    if data.get("threads"):
        cpu_bits.append(str(data["threads"]) + " 线程")
    if data.get("memory_gib") is not None:
        cpu_bits.append("内存 %s GiB" % data["memory_gib"])
    cpu_line = " ".join(bit for bit in cpu_bits if bit)
    if cpu_line:
        lines.append("CPU " + cpu_line)
    for gpu in data.get("gpus") or []:
        if gpu.get("bus"):
            lines.append("GPU " + "  ".join(part for part in (
                str(gpu.get("index", "")),
                gpu.get("name"),
                gpu.get("bus"),
                ("驱动 " + gpu["driver"]) if gpu.get("driver") else "",
                ("VBIOS " + gpu["vbios"]) if gpu.get("vbios") else "",
                " ".join(part for part in (gpu.get("link_speed"), gpu.get("link_width")) if part),
            ) if part))
        elif gpu.get("name"):
            lines.append("GPU " + gpu["name"])
    for nic in data.get("nics") or []:
        lines.append("网卡 " + "  ".join(part for part in (
            nic.get("bus"),
            nic.get("iface"),
            nic.get("name"),
            ("驱动 " + nic["driver"]) if nic.get("driver") else "",
            ("固件 " + nic["firmware"]) if nic.get("firmware") else "",
            nic.get("speed"),
            " ".join(part for part in (nic.get("link_speed"), nic.get("link_width")) if part),
        ) if part))
    for key, value in (data.get("tools") or {}).items():
        lines.append("工具 %s  %s" % (key, value))
    return lines


def html_section(data):
    import html as html_mod

    if not data:
        return ""

    def cell(value):
        return html_mod.escape("" if value is None else str(value))

    rows = []

    def add(label, value):
        if value in ("", None):
            return
        rows.append("<tr><td>%s</td><td>%s</td></tr>" % (cell(label), cell(value)))

    add("主机", data.get("host"))
    add("系统", data.get("os"))
    kernel = " ".join(part for part in (data.get("kernel"), data.get("arch")) if part)
    add("内核", kernel)
    add("机型", data.get("product"))
    add("BIOS", data.get("bios"))
    cpu = data.get("cpu") or ""
    extra = []
    if data.get("sockets"):
        extra.append("%s 路" % data["sockets"])
    if data.get("cores_per_socket"):
        extra.append("每路 %s 核" % data["cores_per_socket"])
    if data.get("threads"):
        extra.append("%s 线程" % data["threads"])
    if data.get("numa_nodes"):
        extra.append("%s NUMA" % data["numa_nodes"])
    if extra:
        cpu = (cpu + "（" + "，".join(extra) + "）").strip()
    add("CPU", cpu)
    if data.get("memory_gib") is not None:
        add("内存", "%s GiB" % data["memory_gib"])
    for gpu in data.get("gpus") or []:
        if gpu.get("bus"):
            add("GPU %s" % gpu.get("index", ""), " ".join(part for part in (
                gpu.get("name"),
                gpu.get("bus"),
                gpu.get("memory"),
                ("驱动 " + gpu["driver"]) if gpu.get("driver") else "",
                ("VBIOS " + gpu["vbios"]) if gpu.get("vbios") else "",
                ("CUDA " + gpu["cuda"]) if gpu.get("cuda") else "",
                " ".join(part for part in (gpu.get("link_speed"), gpu.get("link_width")) if part),
            ) if part))
        elif gpu.get("name"):
            add("GPU", gpu["name"])
    for nic in data.get("nics") or []:
        add(nic.get("bus") or "网卡", " ".join(part for part in (
            nic.get("kind"),
            nic.get("iface"),
            nic.get("name"),
            ("驱动 " + nic["driver"]) if nic.get("driver") else "",
            nic.get("driver_version"),
            ("固件 " + nic["firmware"]) if nic.get("firmware") else "",
            nic.get("speed"),
            " ".join(part for part in (nic.get("link_speed"), nic.get("link_width")) if part),
        ) if part))
    tools = list((data.get("tools") or {}).items())
    if tools:
        rows.append("<tr><td>%s</td><td style=\"line-height:1.7\">%s</td></tr>" % (
            cell("工具"),
            "<br>".join("%s  %s" % (cell(key), cell(value)) for key, value in tools),
        ))
    if not rows:
        return ""
    return "<h2>软硬件配置</h2><table class=\"cfg\">%s</table>" % "".join(rows)


def main():
    data = collect()
    if len(sys.argv) > 1 and sys.argv[1] != "-":
        with open(sys.argv[1], "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    for line in brief(data):
        print(line)


if __name__ == "__main__":
    main()
