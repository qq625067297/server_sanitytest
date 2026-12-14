# 燧原 S60。主机 glibc 较旧，bandwidth / P2P / ECCL 放在 TopsRider 容器里跑。
# 设备发现和 diagnostics 仍在主机上。
import os
import re
import shlex


DEFAULTS = {
    "docker_image": "registry-egc.enflame-tech.com/enflame/topsrider3.6_image_s60:v1.0",
    "library_path": "/opt/tops/lib",
    "bandwidth_test": "/home/enflame/test/bandwidth_benchmark/bin/gcu300/bandwidthTest",
    "simple_p2p": "/home/enflame/test/p2p/simpleP2P",
    "simple_p2p_src": "/opt/tops/samples/Samples/0_Introduction/simpleP2P",
    "mpirun": "mpirun",
    "all_reduce": "eccl_all_reduce_perf",
    "alltoall": "eccl_alltoall_perf",
    "bw_script": "/home/enflame/test/bandwidth_benchmark/run_gcu300_bw_test.sh",
    "p2p_script": "/home/enflame/test/p2p/test_p2p.sh",
    "eccl_script": "/home/enflame/test/eccl/test_eccl.sh",
    "bw_args": "--mode=quick --memory=pinned",
    "all_reduce_args": "-b 1K -e 256M -f 2",
    "alltoall_args": "-b 1K -e 128M -f 2",
    "mounts": "/dev:/dev /home/enflame:/home/enflame /autotest:/autotest",
    "diag_home": "",
    "crosslink_json": "",
}


def spec_of(cfg):
    spec = dict(DEFAULTS)
    raw = (cfg or {}).get("enflame") or {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if value is None or str(value).strip() == "":
                continue
            spec[key] = str(value)
    return spec


def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text or "")


def parse_devices(text):
    devices = []
    for line in strip_ansi(text).splitlines():
        match = re.search(r"\|\s*(\d+)\s+\S+.*?(\d{2}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9])", line)
        if not match:
            continue
        devices.append((int(match.group(1)), match.group(2)))
    return devices


def group_by_bus(devices):
    if not devices:
        return []
    ordered = []
    for index, bdf in devices:
        bus = int(bdf.split(":")[-2], 16)
        ordered.append((bus, index))
    ordered.sort()
    groups = [[ordered[0][1]]]
    prev = ordered[0][0]
    for bus, index in ordered[1:]:
        if bus - prev > 0x20:
            groups.append([index])
        else:
            groups[-1].append(index)
        prev = bus
    return groups


def parse_bandwidth(text):
    pairs = []
    for line in text.splitlines():
        match = re.match(r"\s*(\d+)\s+([0-9]+(?:\.[0-9]+)?)\s*$", line)
        if match:
            pairs.append((int(match.group(1)), float(match.group(2))))
    if not pairs:
        return None
    return pairs[-1][1]


def parse_gcu_matrix(text, heading):
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if heading in line:
            start = index
            break
    if start is None:
        return None
    rows = []
    seen_header = False
    for line in lines[start + 1:]:
        parts = line.split()
        if not parts:
            if rows:
                break
            continue
        if not seen_header and "GCU" in line and not parts[0].startswith("GCU"):
            seen_header = True
            continue
        if parts[0].startswith("GCU"):
            seen_header = True
            vals = []
            for item in parts[1:]:
                if item.lower() == "n/a":
                    vals.append(None)
                else:
                    try:
                        vals.append(float(item))
                    except ValueError:
                        vals.append(None)
            rows.append(vals)
            continue
        if rows:
            break
    return rows or None


def docker_cmd(cfg, env, inner):
    spec = spec_of(cfg)
    image = spec.get("docker_image") or ""
    library = spec.get("library_path") or "/opt/tops/lib"
    mounts = spec.get("mounts") or "/dev:/dev /home/enflame:/home/enflame /autotest:/autotest"
    if isinstance(mounts, str):
        mounts = mounts.split()
    exports = ["LD_LIBRARY_PATH=%s" % library]
    for key, value in sorted((env or {}).items()):
        if value is None or value == "":
            continue
        exports.append("%s=%s" % (key, value))
    script = "; ".join("export %s" % item for item in exports)
    script += "; exec " + " ".join(shlex.quote(str(part)) for part in inner)
    cmd = ["docker", "run", "--rm", "--privileged", "--network", "host"]
    for mount in mounts:
        cmd.extend(["-v", mount])
    cmd.extend(["--entrypoint", "bash", image, "-lc", script])
    return cmd


def bandwidth_argv(cfg, mode, device, quick):
    # 正式测量走 run_gcu300_bw_test.sh。这里只给链路预热用的短跑。
    spec = spec_of(cfg)
    binary = spec.get("bandwidth_test")
    extra = shlex.split(spec.get("bw_args") or "--mode=quick --memory=pinned")
    return [binary, "--%s" % mode, "--device=%s" % device] + extra


def script_cmd(cfg, script, args, env=None):
    inner = ["bash", script] + [str(part) for part in args]
    return docker_cmd(cfg, env or {}, inner)


def bw_log_dir(text):
    for line in (text or "").splitlines():
        match = re.search(r"日志目录\s*:\s*(\S+)", line) or re.search(r"日志保存在\s+(\S+)", line)
        if match:
            return match.group(1)
    return ""


def p2p_group_name(gpus):
    # test_p2p.sh 只写死这三组。
    table = {
        (0, 1, 2, 3): "0_3",
        (4, 5, 6, 7): "4_7",
        (0, 1, 2, 3, 4, 5, 6, 7): "0_7",
    }
    return table.get(tuple(gpus), "")


def split_p2p_runs(text):
    pattern = re.compile(r"测试卡组\s+(\S+)\s+的\s+p2p_(read|write)")
    matches = list(pattern.finditer(text or ""))
    runs = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        runs[(match.group(1), match.group(2))] = text[match.end():end]
    return runs


def eccl_log_paths(text):
    found = {}
    for line in (text or "").splitlines():
        match = re.search(r"Logging to:\s*(\S+)", line)
        if not match:
            continue
        path = match.group(1)
        name = os.path.basename(path)
        kind = "allreduce" if name.startswith("allreduce_") else "alltoall" if name.startswith("alltoall_") else ""
        count = re.search(r"_(\d+)cards_", name)
        if kind and count:
            found[(kind, int(count.group(1)))] = path
    return found


def collective_argv(cfg, name, gpus, end):
    spec = spec_of(cfg)
    key = "all_reduce" if "all_reduce" in name else "alltoall"
    binary = spec.get(key) or ("eccl_all_reduce_perf" if key == "all_reduce" else "eccl_alltoall_perf")
    args = shlex.split(spec.get(key + "_args") or "")
    if end:
        replaced = False
        out = []
        skip = False
        for token in args:
            if skip:
                skip = False
                continue
            if token == "-e":
                out.extend(["-e", end])
                skip = True
                replaced = True
            else:
                out.append(token)
        args = out if replaced else out + ["-e", end]
    mpirun = spec.get("mpirun") or "mpirun"
    return [
        mpirun, "--allow-run-as-root",
        "-np", str(len(gpus)),
        "-x", "TOPS_VISIBLE_DEVICES",
        "-x", "LD_LIBRARY_PATH",
        binary,
    ] + args


def p2p_pairs(gpus):
    pairs = []
    for src in gpus:
        for dst in gpus:
            pairs.append("%s:%s" % (src, dst))
    return ",".join(pairs)


def ensure_p2p(runner):
    spec = spec_of(runner.cfg)
    binary = spec.get("simple_p2p") or "/home/enflame/test/p2p/simpleP2P"
    if os.path.isfile(binary) and os.access(binary, os.X_OK):
        return binary, ""
    src = spec.get("simple_p2p_src") or "/opt/tops/samples/Samples/0_Introduction/simpleP2P"
    built = "/opt/tops/samples/bin/general/simpleP2P"
    runner.note("编译 simpleP2P")
    code, out = runner.sh(
        docker_cmd(runner.cfg, {}, ["bash", "-lc", "make -C %s && cp -f %s %s" % (shlex.quote(src), shlex.quote(built), shlex.quote(binary))]),
        600,
    )
    if code != 0 or not os.path.isfile(binary):
        return "", (out or "")[-500:]
    os.chmod(binary, 0o755)
    return binary, ""
