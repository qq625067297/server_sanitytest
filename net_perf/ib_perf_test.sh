#!/bin/bash
# 按 BDF 做 InfiniBand 带宽和时延测试。时延为单向 2 字节 write/read。统一入口: perf_test.sh ib
# 自动为两个口建立临时命名空间、配置 IPoIB 地址。测完把网口放回根命名空间，并删除临时命名空间。
#
# 用法:
#   ib_perf_test.sh                         # 按网线自动成对，两个口可以不在同一张卡
#   ib_perf_test.sh --bdf 06:00.0           # 指定一个口，按网线找本机对端
#   ib_perf_test.sh --bdf 06:00.0,08:00.0   # 显式指定一对，可以跨网卡
#   ib_perf_test.sh --bdf 06:00.0 --bdf 08:00.0  # 每个口各自按网线找对端
#   ib_perf_test.sh --duration 10 --mps keep --stress 60
#   --stress 秒数  功能测试后，所有端口对同时打流这么久，每 1 秒打印流量，每 5 秒的采样计入最低值。最低值低于原阈值，或端口错误计数增加，判 FAIL。0 表示不压测。
set -u

# setpci 卡在配置空间时不能死等。
setpci() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 5 setpci "$@"
    else
        cmd_limit 5 command setpci "$@"
    fi
}

# sysfs / IB 探测卡住时按时返回，避免整段测试死等。
# GNU timeout 不在时，后台跑并按时杀掉，避免 sysfs 读死等。
sysfs_limit() {
    local sec=$1
    shift
    if command -v timeout >/dev/null 2>&1; then
        command timeout "$sec" "$@"
        return
    fi
    "$@" &
    local pid=$! i rc=0
    for ((i = 0; i < sec; i++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            wait "$pid" 2>/dev/null || rc=$?
            return "$rc"
        fi
        sleep 1
    done
    kill -KILL "$pid" 2>/dev/null || true
    return 124
}

sysfs_cat() {
    sysfs_limit 5 cat "$1"
}

sysfs_exists() {
    sysfs_limit 5 test -e "$1"
}

sysfs_isdir() {
    sysfs_limit 5 test -d "$1"
}

lspci() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 20 lspci "$@"
    else
        cmd_limit 20 command lspci "$@"
    fi
}

ibstat() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 15 ibstat "$@"
    else
        cmd_limit 15 command ibstat "$@"
    fi
}

mlxlink() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 15 mlxlink "$@"
    else
        cmd_limit 15 command mlxlink "$@"
    fi
}

mlxconfig() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 20 mlxconfig "$@"
    else
        cmd_limit 20 command mlxconfig "$@"
    fi
}

# ip / ss 探测卡住时按时返回。打流进程本身不走这里。
cmd_limit() {
    local sec=$1
    shift
    if command -v timeout >/dev/null 2>&1; then
        command timeout "$sec" "$@"
        return
    fi
    "$@" &
    local pid=$! rc=0 end
    end=$(( $(date +%s) + sec ))
    while kill -0 "$pid" 2>/dev/null; do
        if [ "$(date +%s)" -ge "$end" ]; then
            kill -KILL "$pid" 2>/dev/null || true
            local reap_end
            reap_end=$(( $(date +%s) + 2 ))
            while kill -0 "$pid" 2>/dev/null; do
                if [ "$(date +%s)" -ge "$reap_end" ]; then
                    return 124
                fi
                sleep 1
            done
            wait "$pid" 2>/dev/null || true
            return 124
        fi
        sleep 1
    done
    wait "$pid" 2>/dev/null || rc=$?
    return "$rc"
}

ORIG_ARGS=("$@")
DURATION=5
SIZE=512K
MPS_MODE=512
STRESS_SEC=0
STRESS_INTERVAL=5
PORT=18515
LAT_SIZE=2
LAT_ITERS=100000
# 直连 HDR 上 2 字节 typical 通常 1–2us。超过这个值说明路径异常。
LAT_WRITE_MAX=5
LAT_READ_MAX=8
BDF_ARGS=()

usage() {
    sed -n '2,11p' "$0"
    exit 2
}

while [ $# -gt 0 ]; do
    case "$1" in
        --duration) DURATION=$2; shift 2 ;;
        --size) SIZE=$2; shift 2 ;;
        --mps) MPS_MODE=$2; shift 2 ;;
        --stress) STRESS_SEC=$2; shift 2 ;;
        --bdf) BDF_ARGS+=("$2"); shift 2 ;;
        -h|--help) usage ;;
        *) echo "未知参数: $1"; usage ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "需要 root"
    exit 1
fi
if ! [[ "$DURATION" =~ ^[0-9]+$ ]] || [ "$DURATION" -lt 1 ]; then
    echo "--duration 必须是正整数"
    exit 2
fi
if [ "$MPS_MODE" != "512" ] && [ "$MPS_MODE" != "keep" ]; then
    echo "--mps 只能是 512 或 keep"
    exit 2
fi
if ! command -v python3 >/dev/null 2>&1; then
    echo "没有 python3，无法生成 summary.json"
    exit 1
fi
if ! [[ "$STRESS_SEC" =~ ^[0-9]+$ ]]; then
    echo "--stress 必须是大于等于 0 的整数秒"
    exit 2
fi

if [ -z "${_IB_PERF_WRAP:-}" ]; then
    # 允许入口注入 RUN_ID（当次 stamp），避免远端复用/mtime 兜底拉错目录
    RUN_ID="${RUN_ID:-ib_$(date +%Y%m%d%H%M%S)}"
    RUNDIR="$(pwd)/logs/${RUN_ID}"
    mkdir -p "$RUNDIR"
    LOG="$RUNDIR/${RUN_ID}.log"
    : > "$LOG"
    export _IB_PERF_WRAP=1
    export IB_PERF_LOG="$LOG"
    if command -v stdbuf >/dev/null 2>&1; then
        if [ "${#ORIG_ARGS[@]}" -gt 0 ]; then
            exec stdbuf -oL -eL /bin/bash "$0" "${ORIG_ARGS[@]}" > >(stdbuf -oL tee -a "$LOG") 2>&1
        else
            exec stdbuf -oL -eL /bin/bash "$0" > >(stdbuf -oL tee -a "$LOG") 2>&1
        fi
    elif [ "${#ORIG_ARGS[@]}" -gt 0 ]; then
        exec /bin/bash "$0" "${ORIG_ARGS[@]}" > >(tee -a "$LOG") 2>&1
    else
        exec /bin/bash "$0" > >(tee -a "$LOG") 2>&1
    fi
fi
LOG=$IB_PERF_LOG
CASE_FILE=$(mktemp)

note_case() {
    command -v python3 >/dev/null 2>&1 || return 0
    cmd_limit 15 python3 - "$@" >> "$CASE_FILE" <<'PY'
import json, sys
num = {"gbps","min_gbps","avg_gbps","max_gbps","tool_gbps","threshold","loss_pct","t_min","t_typical","t_avg","t_max","samples","errors","duration_s","iterations","msg_rate","p50"}
obj = {}
for a in sys.argv[1:]:
    if "=" not in a:
        continue
    k, v = a.split("=", 1)
    if v == "" or v == "-":
        continue
    if k in num:
        try:
            obj[k] = float(v) if "." in v else int(v)
            continue
        except ValueError:
            pass
    obj[k] = v
if obj:
    print(json.dumps(obj, ensure_ascii=False))
PY
}

write_json() {
    local out page sumf verdict=PASS rundir
    rundir=$(dirname "$LOG")
    out="$rundir/summary.json"
    page="$rundir/report.html"
    sumf=$(mktemp)
    if [ "${#RESULTS[@]}" -gt 0 ]; then
        printf '%s\n' "${RESULTS[@]}" > "$sumf"
        grep -q FAIL "$sumf" && verdict=FAIL
        if [ "$verdict" != "FAIL" ] && grep -q '"verdict": "FAIL"' "$CASE_FILE" 2>/dev/null; then
            verdict=FAIL
        fi
    else
        verdict=FAIL
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        echo "没有 python3，未生成 summary.json 和 report.html"
        rm -f "$sumf"
        return 1
    fi
    if ! cmd_limit 60 python3 - "$CASE_FILE" "$sumf" "$out" "$page" ib "$LOG" "$verdict" "$(hostname 2>/dev/null || echo unknown)" "${ORIG_ARGS[*]:-}" "$(cd "$(dirname "$0")" && pwd)/platform_info.py" "$(dirname "$LOG")/platform.json" <<'PY'
import datetime, html, importlib.util, json, os, sys
case_path, sum_path, out, page, mode, log, verdict, host, args, plat_py, plat_json = sys.argv[1:12]
cases = []
try:
    with open(case_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
except FileNotFoundError:
    pass
summary = []
try:
    with open(sum_path, encoding="utf-8") as f:
        summary = [ln.rstrip("\n") for ln in f if ln.strip()]
except FileNotFoundError:
    pass
now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
platform = {}
plat_mod = None
if os.path.isfile(plat_py):
    spec = importlib.util.spec_from_file_location("platform_info", plat_py)
    plat_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plat_mod)
if os.path.isfile(plat_json):
    try:
        with open(plat_json, encoding="utf-8") as f:
            platform = json.load(f)
    except (OSError, ValueError):
        platform = {}
if not platform and plat_mod is not None:
    platform = plat_mod.collect()
doc = {
    "mode": mode,
    "host": host,
    "time": now,
    "args": args,
    "log": log,
    "verdict": verdict,
    "summary": summary,
    "cases": cases,
    "platform": platform,
}
with open(out, "w", encoding="utf-8") as f:
    json.dump(doc, f, ensure_ascii=False, indent=2)
    f.write("\n")

def esc(v):
    return html.escape("" if v is None else str(v))

def num(c, *keys):
    vals = [c[k] for k in keys if k in c and c[k] not in ("", None)]
    return vals

def value_text(c):
    bits = []
    if "gbps" in c:
        bits.append("%s Gb/s" % c["gbps"])
    if "forward_gbps" in c or "reverse_gbps" in c:
        bits.append("正向 %s / 反向 %s" % (c.get("forward_gbps", ""), c.get("reverse_gbps", "")))
    mm = num(c, "min_gbps", "avg_gbps", "max_gbps")
    if mm:
        bits.append("min/avg/max %s" % "/".join(str(x) for x in mm))
    if "tool_gbps" in c:
        bits.append("工具平均 %s Gb/s" % c["tool_gbps"])
    if "loss_pct" in c:
        bits.append("丢包 %s%%" % c["loss_pct"])
    if "t_typical" in c:
        bits.append("typical %s us" % c["t_typical"])
    lat = num(c, "t_min", "t_avg", "t_max")
    if lat and "t_typical" in c:
        bits.append("min/avg/max %s us" % "/".join(str(x) for x in lat))
    if "p50" in c:
        bits.append("p50 %s us" % c["p50"])
        extra = num(c, "t_min", "t_avg", "t_max")
        if extra:
            bits.append("min/avg/max %s us" % "/".join(str(x) for x in extra))
    if "samples" in c:
        bits.append("样本 %s" % c["samples"])
    if "errors" in c:
        bits.append("错误 +%s" % c["errors"])
    if "detail" in c:
        bits.append(str(c["detail"]))
    return "；".join(bits)

def threshold_text(c):
    if "threshold" not in c:
        return ""
    unit = "us" if c.get("kind") == "latency" or c.get("unit") == "usec" else "Gb/s"
    return "%s %s" % (c["threshold"], unit)

titles = {"bandwidth": "带宽", "latency": "时延", "stress": "压测"}
order = ["bandwidth", "latency", "stress"]
groups = {k: [] for k in order}
other = []
for c in cases:
    if c.get("kind") in groups:
        groups[c["kind"]].append(c)
    else:
        other.append(c)
rows = []
for kind in order + ["other"]:
    items = other if kind == "other" else groups.get(kind, [])
    if not items:
        continue
    rows.append('<h2>%s</h2><table><tr><th>测试项</th><th>端口</th><th>方向</th><th>数值</th><th>阈值</th><th>判定</th></tr>' % esc(titles.get(kind, "其他")))
    for c in items:
        vd = c.get("verdict") or ""
        cls = "pass" if vd == "PASS" else ("fail" if vd == "FAIL" else "")
        rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class=\"num\">%s</td><td>%s</td><td class=\"%s\">%s</td></tr>" % (
            esc(c.get("name")), esc(c.get("link") or c.get("dev")), esc(c.get("mode")),
            esc(value_text(c)), esc(threshold_text(c)), cls, esc(vd)))
    rows.append("</table>")
sum_html = "<pre>%s</pre>" % esc("\n".join(summary)) if summary else "<p>没有汇总行</p>"
title = "IB 网络性能" if mode == "ib" else "以太网性能"
page_html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>%s</title>
<style>
body { font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; margin: 24px; color: #142018; }
h1 { font-size: 20px; margin: 0 0 8px; }
h2 { font-size: 16px; margin: 22px 0 8px; }
.meta { color: #355; margin-bottom: 16px; }
.verdict { display: inline-block; padding: 2px 8px; font-weight: 650; }
.verdict.pass { color: #146c36; }
.verdict.fail { color: #a12622; }
table { border-collapse: collapse; width: 100%%; margin-bottom: 8px; }
th, td { border: 1px solid #9db8a2; padding: 6px 8px; vertical-align: top; font-size: 13px; }
th { background: #1f7a45; color: #fff; text-align: left; }
td.num { font-variant-numeric: tabular-nums; }
td.pass { color: #146c36; font-weight: 650; }
td.fail { color: #a12622; font-weight: 650; }
pre { background: #f4fbf6; border: 1px solid #9db8a2; padding: 10px; overflow: auto; font-size: 12px; }
table.cfg { width: auto; min-width: 720px; }
table.cfg td:first-child { width: 140px; background: #e7f6ea; white-space: nowrap; }
</style>
</head>
<body>
<h1>%s <span class="verdict %s">%s</span></h1>
<p class="meta">主机 %s<br>时间 %s<br>参数 %s<br>日志 %s</p>
%s
%s
<h2>汇总原文</h2>
%s
</body>
</html>
""" % (esc(title), esc(title), "pass" if verdict == "PASS" else "fail", esc(verdict), esc(host), esc(now), esc(args), esc(log), plat_mod.html_section(platform) if plat_mod else "", "".join(rows), sum_html)
with open(page, "w", encoding="utf-8") as f:
    f.write(page_html)
PY
    then
        echo "summary.json 生成失败"
        rm -f "$sumf" "$CASE_FILE"
        return 1
    fi
    if [ ! -f "$out" ]; then
        echo "summary.json 未写出"
        rm -f "$sumf" "$CASE_FILE"
        return 1
    fi
    echo "数据: $out"
    echo "报告: $page"
    rm -f "$sumf" "$CASE_FILE"
}

# 外部 printf 在退出时会刷出。流量行同时写入日志和当前终端，不经过 bash 的缓冲。
say() {
    local line=$1 bin=/usr/bin/printf
    [ -x "$bin" ] || bin=/bin/printf
    # /dev/tty 在没有控制终端时打开会报 ENXIO。-w 只看权限，拦不住。
    # 有终端就写终端并单独记日志，避免再进 tee 重复一行；没有终端就交给 stdout。
    if ( "$bin" '%s\n' "$line" >/dev/tty ) 2>/dev/null; then
        "$bin" '%s\n' "$line" >> "$LOG"
    else
        "$bin" '%s\n' "$line"
    fi
}

collect_platform() {
    local py
    py="$(cd "$(dirname "$0")" && pwd)/platform_info.py"
    if [ ! -f "$py" ] || ! command -v python3 >/dev/null 2>&1; then
        return 0
    fi
    cmd_limit 30 python3 "$py" "$(dirname "$LOG")/platform.json" || true
}

echo "日志: $LOG"
collect_platform
echo "打流: 多对端口同时打同一项，这项结束再打下一项"
if [ "$STRESS_SEC" -gt 0 ]; then
    echo "压测: 功能测试后所有端口对同时打流 ${STRESS_SEC}s，每 1s 打印流量，每 ${STRESS_INTERVAL}s 的采样计入最低值"
fi

SRV_PID=""
CLI_PID=""
STRESS_NOW=0
STRESS_PIDS=()
STRESS_READY=()
PAIR_BDF=()
MARK_IF=0
MARK_NS=0
IB_HELD_DN=()
RESTORE_IF=()
CREATED_NS=()

run_cmd() {
    cmd_limit 15 "$@"
}

# 子进程被杀掉后仍可能卡在驱动里。等到时限就返回，避免收尾死等。
wait_pid() {
    local pid=$1 sec=${2:-20} i rc=0
    [ -n "$pid" ] || return 0
    for ((i = 0; i < sec; i++)); do
        if ! kill -0 "$pid" 2>/dev/null; then
            wait "$pid" 2>/dev/null || rc=$?
            return "$rc"
        fi
        sleep 1
    done
    kill -KILL "$pid" 2>/dev/null || true
    return 124
}

grab_field() {
    local file=$1 key=$2
    sed -n "s/.*${key}[[:space:]]*:[[:space:]]*\\([^[:space:]]*\\).*/\\1/p" "$file" | head -n 1
}

kill_tree() {
    local pid=$1 sig=$2 child
    [ -n "$pid" ] || return 0
    [ -d "/proc/$pid" ] || return 0
    for child in $(ps -o pid= --ppid "$pid" 2>/dev/null); do
        kill_tree "$child" "$sig"
    done
    kill "-$sig" "$pid" 2>/dev/null || true
}

kill_server() {
    local sp
    if [ "${#STRESS_PIDS[@]}" -gt 0 ]; then
        for sp in "${STRESS_PIDS[@]}"; do
            [ -n "$sp" ] || continue
            kill_tree "$sp" TERM
        done
        for sp in "${STRESS_PIDS[@]}"; do
            [ -n "$sp" ] || continue
            wait_pid "$sp" 20 || true
        done
        STRESS_PIDS=()
    fi
    if [ -n "${CLI_PID:-}" ] && kill -0 "$CLI_PID" 2>/dev/null; then
        kill "$CLI_PID" 2>/dev/null || true
        wait_pid "$CLI_PID" 20 || true
    fi
    CLI_PID=""
    if [ -n "${SRV_PID}" ] && kill -0 "$SRV_PID" 2>/dev/null; then
        kill "$SRV_PID" 2>/dev/null || true
        wait_pid "$SRV_PID" 20 || true
    fi
    SRV_PID=""
}

ns_has_if() {
    local ns=$1 ifn=$2
    if [ "$ns" = "1" ]; then
        cmd_limit 10 ip link show "$ifn" >/dev/null 2>&1
    else
        cmd_limit 15 ip netns exec "$ns" ip link show "$ifn" >/dev/null 2>&1
    fi
}

wait_lower_up() {
    local ns=$1 ifn=$2 i
    for i in $(seq 1 10); do
        if [ "$ns" = "1" ]; then
            cmd_limit 10 ip link show "$ifn" 2>/dev/null | grep -q 'LOWER_UP' && return 0
        else
            cmd_limit 15 ip netns exec "$ns" ip link show "$ifn" 2>/dev/null | grep -q 'LOWER_UP' && return 0
        fi
        sleep 0.3
    done
    echo "$ifn 放回 ${ns} 后没有 LOWER_UP"
    return 1
}

move_if() {
    local ifn=$1 src=$2 dst=$3
    if [ "$src" = "$dst" ]; then
        return 0
    fi
    if [ "$src" = "1" ]; then
        run_cmd ip link set "$ifn" netns "$dst"
    else
        run_cmd ip netns exec "$src" ip link set "$ifn" netns "$dst"
    fi
}

restore_moved() {
    local i n src ifn
    kill_server
    n=${#RESTORE_IF[@]}
    for ((i=n-1; i>=0; i--)); do
        ifn=${RESTORE_IF[$i]}
        src=""
        if ns_has_if 1 "$ifn"; then
            src=1
        else
            local ns
            for ns in $(cmd_limit 15 ip netns list | awk '{print $1}'); do
                if ns_has_if "$ns" "$ifn"; then
                    src=$ns
                    break
                fi
            done
        fi
        if [ -z "$src" ]; then
            echo "找不到 $ifn，无法放回根命名空间"
            continue
        fi
        if [ "$src" != "1" ]; then
            run_cmd ip netns exec "$src" ip addr flush dev "$ifn"
        else
            run_cmd ip addr flush dev "$ifn"
        fi
        move_if "$ifn" "$src" 1
        run_cmd ip link set "$ifn" up
        wait_lower_up 1 "$ifn"
    done
    RESTORE_IF=()
    if [ "${#CREATED_NS[@]}" -gt 0 ]; then
        local cns
        for cns in "${CREATED_NS[@]}"; do
            run_cmd ip netns delete "$cns"
        done
    fi
    CREATED_NS=()
}

begin_pair_setup() {
    MARK_IF=${#RESTORE_IF[@]}
    MARK_NS=${#CREATED_NS[@]}
}

rollback_pair_setup() {
    local i ifn src ns
    if [ "${#RESTORE_IF[@]}" -gt "$MARK_IF" ]; then
        for ((i=${#RESTORE_IF[@]}-1; i>=MARK_IF; i--)); do
            ifn=${RESTORE_IF[$i]}
            src=""
            if ns_has_if 1 "$ifn"; then
                src=1
            else
                for ns in $(cmd_limit 15 ip netns list | awk '{print $1}'); do
                    if ns_has_if "$ns" "$ifn"; then
                        src=$ns
                        break
                    fi
                done
            fi
            if [ -n "$src" ] && [ "$src" != "1" ]; then
                cmd_limit 15 ip netns exec "$src" ip addr flush dev "$ifn" >/dev/null 2>&1 || true
                move_if "$ifn" "$src" 1 || true
                cmd_limit 10 ip link set "$ifn" up >/dev/null 2>&1 || true
            fi
        done
        if [ "$MARK_IF" -eq 0 ]; then
            RESTORE_IF=()
        else
            RESTORE_IF=("${RESTORE_IF[@]:0:MARK_IF}")
        fi
    fi
    if [ "${#CREATED_NS[@]}" -gt "$MARK_NS" ]; then
        for ((i=MARK_NS; i<${#CREATED_NS[@]}; i++)); do
            cmd_limit 15 ip netns delete "${CREATED_NS[$i]}" >/dev/null 2>&1 || true
        done
        if [ "$MARK_NS" -eq 0 ]; then
            CREATED_NS=()
        else
            CREATED_NS=("${CREATED_NS[@]:0:MARK_NS}")
        fi
    fi
}

release_pair() {
    rollback_pair_setup
}

restore_ib_probe() {
    local bdf
    [ "${#IB_HELD_DN[@]}" -eq 0 ] && return 0
    for bdf in "${IB_HELD_DN[@]}"; do
        command -v mlxlink >/dev/null 2>&1 || continue
        mlxlink -d "$bdf" -p 1 -a UP >/dev/null 2>&1 || true
    done
    IB_HELD_DN=()
}

trap 'restore_ib_probe; restore_moved' EXIT
trap 'restore_ib_probe; restore_moved; exit 130' INT
trap 'restore_ib_probe; restore_moved; exit 143' TERM

if pgrep -x ib_write_bw >/dev/null || pgrep -x ib_send_bw >/dev/null; then
    echo "已有 ib_write_bw / ib_send_bw 在跑，先停掉再测"
    pgrep -a ib_write_bw || true
    pgrep -a ib_send_bw || true
    exit 1
fi

norm_bdf() {
    local b=${1,,}
    if [[ ! "$b" =~ ^[0-9a-f]{4}: ]]; then
        b="0000:${b}"
    fi
    if ! sysfs_exists "/sys/bus/pci/devices/$b"; then
        echo "找不到 PCI 设备 $b" >&2
        return 1
    fi
    printf '%s\n' "$b"
}

ibdev_of() {
    local bdf=$1 d
    d=$(timeout 5 bash -c 'echo /sys/bus/pci/devices/"$1"/infiniband/*' _ "$bdf")
    if ! sysfs_exists "$d"; then
        echo "$bdf 不是 InfiniBand 设备" >&2
        return 1
    fi
    basename "$d"
}

ipoib_lines() {
    local ns=$1
    local runner='
for p in /sys/class/net/*; do
    timeout 5 test -e "$p/device" || continue
    [ "$(timeout 5 cat "$p/type" 2>/dev/null || true)" = "32" ] || continue
    echo "$(basename "$p") $(basename "$(timeout 5 readlink -f "$p/device")")"
done'
    if [ "$ns" = "1" ]; then
        bash -c "$runner"
    else
        cmd_limit 60 ip netns exec "$ns" bash -c "$runner"
    fi
}

lookup_if() {
    local want=$1 ns line ifn
    line=$(ipoib_lines 1 | awk -v w="$want" '$2==w {print $1; exit}')
    if [ -n "$line" ]; then
        echo "1 $line"
        return 0
    fi
    for ns in $(cmd_limit 15 ip netns list | awk '{print $1}'); do
        line=$(ipoib_lines "$ns" | awk -v w="$want" '$2==w {print $1; exit}')
        if [ -n "$line" ]; then
            echo "$ns $line"
            return 0
        fi
    done
    return 1
}

get_pcie_cap() {
    local bdf=$1 cap_ptr ptr cap_id next_ptr hops=0
    cap_ptr=$(setpci -s "$bdf" 0x34.B 2>/dev/null) || { echo ""; return; }
    ptr=$((16#$cap_ptr))
    while [ "$ptr" -ne 0 ]; do
        hops=$((hops + 1))
        if [ "$hops" -gt 48 ]; then
            echo ""
            return
        fi
        cap_id=$(setpci -s "$bdf" "$(printf '0x%x' "$ptr").B" 2>/dev/null) || { echo ""; return; }
        if [ "$cap_id" = "10" ]; then
            echo "$ptr"
            return
        fi
        next_ptr=$(setpci -s "$bdf" "$(printf '0x%x' $((ptr + 1))).B" 2>/dev/null) || { echo ""; return; }
        ptr=$((16#$next_ptr))
    done
    echo ""
}

mps_bytes() {
    local bdf=$1 cap off val
    cap=$(get_pcie_cap "$bdf")
    [ -z "$cap" ] && { echo "na"; return; }
    off=$((cap + 8))
    val=$((16#$(setpci -s "$bdf" "$(printf '0x%x' "$off").B")))
    case $(( (val >> 5) & 7 )) in
        0) echo 128 ;;
        1) echo 256 ;;
        2) echo 512 ;;
        3) echo 1024 ;;
        4) echo 2048 ;;
        5) echo 4096 ;;
        *) echo "?" ;;
    esac
}

set_mps_enc() {
    local bdf=$1 enc=$2 cap off byte new
    cap=$(get_pcie_cap "$bdf")
    if [ -z "$cap" ]; then
        echo "  跳过 $bdf (没有 PCIe capability)"
        return
    fi
    off=$((cap + 8))
    byte=$((16#$(setpci -s "$bdf" "$(printf '0x%x' "$off").B")))
    new=$(( (byte & 16#1F) | (enc << 5) ))
    setpci -s "$bdf" "$(printf '0x%x' "$off").B=$(printf '%02x' "$new")" >/dev/null
}

apply_mps_bdf() {
    local bdf=$1 path i
    local chain=()
    path=$(timeout 5 readlink -f "/sys/bus/pci/devices/$bdf")
    while sysfs_exists "$path/vendor"; do
        chain+=("$(basename "$path")")
        path=$(dirname "$path")
    done
    for ((i=${#chain[@]}-1; i>=0; i--)); do
        set_mps_enc "${chain[$i]}" 2
    done
    local got
    got=$(mps_bytes "$bdf")
    echo "$bdf MaxPayload=${got} bytes"
    [ "$got" = "512" ]
}

port_rate() {
    local dev=$1
    ibstat "$dev" | awk '/^[[:space:]]*Rate:/ {print $2; exit}'
}

port_state() {
    local dev=$1
    ibstat "$dev" | awk '/^[[:space:]]*State:/ {print $2; exit}'
}

pcie_role() {
    local line
    line=$(lspci -vvvs "$1" | awk '/Express \(/ { print; exit }')
    case "$line" in
        *"Root Port"*) echo RP ;;
        *"Upstream Port"*) echo USP ;;
        *"Downstream Port"*) echo DSP ;;
        *Endpoint*) echo EP ;;
        *) echo OTHER ;;
    esac
}

link_token() {
    local line=$1 kind=$2
    if [ "$kind" = Speed ]; then
        echo "$line" | sed -n 's/.*Speed \([0-9.][0-9.]*GT\/s\).*/\1/p'
    else
        echo "$line" | sed -n 's/.*Width \(x[0-9][0-9]*\).*/\1/p'
    fi
}

# 一条链路的上限是两端能力的较小值。Gen4 EP 对面的 Gen5 DSP 协商到 16GT/s 不算降速。
lesser_link() {
    local kind=$1 a=$2 b=$3 na nb
    [ -z "$a" ] && { printf '%s\n' "$b"; return; }
    [ -z "$b" ] && { printf '%s\n' "$a"; return; }
    if [ "$kind" = speed ]; then
        na=${a%GT/s}
        nb=${b%GT/s}
    else
        na=${a#x}
        nb=${b#x}
    fi
    awk -v a="$na" -v b="$nb" -v ta="$a" -v tb="$b" 'BEGIN { if ((a + 0) <= (b + 0)) print ta; else print tb }'
}

check_pcie_path() {
    local bdf=$1 path i dev role cap sta n partner es ew status bad=0
    local chain=() roles=() cap_s=() cap_w=() sta_s=() sta_w=()
    path=$(timeout 5 readlink -f "/sys/bus/pci/devices/$bdf")
    while sysfs_exists "$path/vendor"; do
        dev=$(basename "$path")
        chain+=("$dev")
        roles+=("$(pcie_role "$dev")")
        cap=$(lspci -vvvs "$dev" | awk '/LnkCap:/{print; exit}')
        sta=$(lspci -vvvs "$dev" | awk '/LnkSta:/{print; exit}')
        cap_s+=("$(link_token "$cap" Speed)")
        cap_w+=("$(link_token "$cap" Width)")
        sta_s+=("$(link_token "$sta" Speed)")
        sta_w+=("$(link_token "$sta" Width)")
        path=$(dirname "$path")
    done
    n=${#chain[@]}
    echo "PCIe ${bdf}"
    for ((i=n-1; i>=0; i--)); do
        role=${roles[$i]}
        partner=-1
        case "$role" in
            EP|USP) [ $((i + 1)) -lt "$n" ] && partner=$((i + 1)) ;;
            RP|DSP) [ "$i" -gt 0 ] && partner=$((i - 1)) ;;
        esac
        es=${cap_s[$i]}
        ew=${cap_w[$i]}
        if [ "$partner" -ge 0 ]; then
            es=$(lesser_link speed "${cap_s[$i]}" "${cap_s[$partner]}")
            ew=$(lesser_link width "${cap_w[$i]}" "${cap_w[$partner]}")
        fi
        status=OK
        if [ -z "${sta_s[$i]}" ] || [ -z "${sta_w[$i]}" ] || [ "${sta_w[$i]}" = "x0" ]; then
            status=FAIL
            bad=1
        elif [ -n "$es" ] && [ "${sta_s[$i]}" != "$es" ]; then
            status=FAIL
            bad=1
        elif [ -n "$ew" ] && [ "${sta_w[$i]}" != "$ew" ]; then
            status=FAIL
            bad=1
        fi
        printf '  %-5s %-16s %-8s %-4s  %s\n' "$role" "${chain[$i]}" "${sta_s[$i]:-?}" "${sta_w[$i]:-?}" "$status"
    done
    [ "$bad" -eq 0 ]
}

numa_of() {
    sysfs_cat "/sys/bus/pci/devices/$1/numa_node"
}

# 在网卡自己的 NUMA 上选一个核。同一节点上的对端传入 skip，避开同一个核。
pick_cpu() {
    local bdf=$1 skip=${2:-}
    local numa cpus=() c n i chosen
    numa=$(numa_of "$bdf")
    if [ "$numa" = "-1" ]; then
        cpus=(1 2)
    else
        while IFS= read -r c; do
            [ -n "$c" ] && cpus+=("$c")
        done < <(lscpu -p=CPU,NODE | awk -F, -v n="$numa" '$1 !~ /^#/ && $2==n {print $1}')
    fi
    n=${#cpus[@]}
    if [ "$n" -lt 1 ]; then
        echo "$bdf 没有可用 CPU" >&2
        return 1
    fi
    if [ "$n" -gt 8 ]; then
        i=8
    else
        i=0
    fi
    chosen=${cpus[$i]}
    if [ -n "$skip" ] && [ "$chosen" = "$skip" ]; then
        if [ "$n" -lt 2 ]; then
            echo "$bdf 所在 NUMA 只有 1 个 CPU，无法和对端错开" >&2
            return 1
        fi
        if [ $((i + 2)) -lt "$n" ]; then
            chosen=${cpus[$((i + 2))]}
        else
            chosen=${cpus[$(((i + 1) % n))]}
        fi
    fi
    echo "$chosen"
}

# 每个 Port GUID 起一个 opensm。同一 GUID 已在跑则跳过，避免叠多个 SM。
init_ib() {
    local guids=() g dev state all=0 i started=0
    if ! command -v opensm >/dev/null 2>&1; then
        echo "没有 opensm，无法初始化 IB"
        exit 1
    fi
    while IFS= read -r g; do
        [ -n "$g" ] && guids+=("$g")
    done < <(ibstat | awk '/Port GUID/ {print $NF}')
    if [ ${#guids[@]} -eq 0 ]; then
        echo "ibstat 没有 Port GUID"
        exit 1
    fi
    echo "===== IB 初始化 ====="
    for g in "${guids[@]}"; do
        if pgrep -af opensm | grep -q -- "-g ${g}"; then
            echo "${g}  opensm 已在运行"
            continue
        fi
        opensm -g "$g" -B -p 14
        echo "${g}  opensm 已启动"
        started=1
    done
    for i in $(seq 1 20); do
        all=1
        for dev in /sys/class/infiniband/*; do
            sysfs_isdir "$dev" || continue
            state=$(ibstat "$(basename "$dev")" | awk '/^[[:space:]]*State:/ {print $2; exit}')
            if [ "$state" != "Active" ]; then
                all=0
                break
            fi
        done
        [ "$all" -eq 1 ] && break
        sleep 1
    done
    for dev in /sys/class/infiniband/*; do
        sysfs_isdir "$dev" || continue
        dev=$(basename "$dev")
        state=$(ibstat "$dev" | awk '/^[[:space:]]*State:/ {print $2; exit}')
        echo "${dev}  ${state}"
    done
    if [ "$all" -ne 1 ]; then
        echo "有端口没有进入 Active"
    fi
}

# 正在跑的模式看 PCI class / link_layer。以太网模式也会有 infiniband 目录（RoCE），不能用目录判断。
# mlxconfig 的 LINK_TYPE 是下次启动的配置，改完要重启。
is_ib_now() {
    local bdf=$1 class d ll
    class=$(sysfs_cat "/sys/bus/pci/devices/$bdf/class" 2>/dev/null || true)
    [ "$class" = "0x020700" ] && return 0
    for d in /sys/bus/pci/devices/"$bdf"/infiniband/*; do
        sysfs_exists "$d/ports/1/link_layer" || continue
        ll=$(sysfs_cat "$d/ports/1/link_layer" 2>/dev/null || true)
        [ "$ll" = "InfiniBand" ] && return 0
    done
    return 1
}

cx_ports_of_slot() {
    local slot=$1 p bdf
    for p in /sys/bus/pci/devices/"${slot}".*; do
        sysfs_exists "$p" || continue
        bdf=$(basename "$p")
        sysfs_exists "$p/physfn" && continue
        [ "$(sysfs_cat "$p/vendor" 2>/dev/null || true)" = "0x15b3" ] || continue
        case "$(sysfs_cat "$p/class" 2>/dev/null || true)" in
            0x020000|0x020700) printf '%s\n' "$bdf" ;;
        esac
    done
}

require_ib_mode() {
    local targets=() arg one slot bdf fn port cfg key val
    local -A SEEN=() SETS=()
    local bad=0

    add_target() {
        local b=$1
        [ -n "${SEEN[$b]+x}" ] && return 0
        SEEN[$b]=1
        targets+=("$b")
    }

    if [ "${#BDF_ARGS[@]}" -eq 0 ]; then
        for bdf in /sys/bus/pci/devices/*; do
            bdf=$(basename "$bdf")
            slot=${bdf%.*}
            while IFS= read -r one; do
                [ -n "$one" ] && add_target "$one"
            done < <(cx_ports_of_slot "$slot")
        done
    else
        for arg in "${BDF_ARGS[@]}"; do
            if [[ "$arg" == *,* ]]; then
                one=$(norm_bdf "${arg%%,*}") || exit 1
                add_target "$one"
                one=$(norm_bdf "${arg##*,}") || exit 1
                add_target "$one"
            else
                one=$(norm_bdf "$arg") || exit 1
                slot=${one%.*}
                while IFS= read -r bdf; do
                    [ -n "$bdf" ] && add_target "$bdf"
                done < <(cx_ports_of_slot "$slot")
            fi
        done
    fi

    [ "${#targets[@]}" -eq 0 ] && return 0
    echo "===== 网卡模式 ====="
    local unsupported=0 need_reboot=0 cfg_out=""
    for bdf in "${targets[@]}"; do
        if is_ib_now "$bdf"; then
            echo "$bdf  IB"
            continue
        fi
        bad=1
        fn=${bdf##*.}
        port=$((16#$fn + 1))
        slot=${bdf%.*}
        cfg="${slot}.0"
        sysfs_exists "/sys/bus/pci/devices/$cfg" || cfg=$bdf
        key="LINK_TYPE_P${port}"
        val=""
        cfg_out=""
        if command -v mlxconfig >/dev/null 2>&1; then
            cfg_out=$(mlxconfig -d "$cfg" q 2>/dev/null || true)
            val=$(printf '%s\n' "$cfg_out" | awk -v k="$key" '$1==k {print $2; exit}')
        fi
        if [ -n "$cfg_out" ] && [ -z "$val" ]; then
            echo "$bdf  当前不是 IB 模式，这张卡不支持 ${key}，不能切到 IB"
            unsupported=1
        elif [[ "$val" == IB* || "$val" == *"(1)"* ]]; then
            echo "$bdf  配置已是 IB，当前仍不是 IB 模式，重启后生效"
            need_reboot=1
        else
            echo "$bdf  当前不是 IB 模式${val:+（${key}=${val}）}"
            SETS[$cfg]="${SETS[$cfg]:-} ${key}=1"
        fi
    done
    if [ "$bad" -ne 0 ]; then
        if [ "$unsupported" -ne 0 ]; then
            echo "这张卡没有 LINK_TYPE，不能切成 IB。IB 测试需要本身支持 InfiniBand 的网卡。"
        fi
        if [ "${#SETS[@]}" -gt 0 ]; then
            echo "请把网卡切成 IB 模式。mlxconfig 只写入下次启动配置，执行后需要重启才生效："
            for cfg in "${!SETS[@]}"; do
                echo "  mlxconfig -d $cfg -y set${SETS[$cfg]}"
            done
            echo "  reboot"
        elif [ "$need_reboot" -ne 0 ]; then
            echo "配置已写入，重启后生效："
            echo "  reboot"
        fi
        exit 1
    fi
}

shopt -s nullglob
PAIR_LIST=()
require_ib_mode

ib_phys_up() {
    local dev=$1 s
    dev=$(ibdev_of "$1" 2>/dev/null) || return 1
    s=$(sysfs_cat "/sys/class/infiniband/$dev/ports/1/phys_state" 2>/dev/null || echo 0)
    s=${s%%:*}
    [ "$s" = "5" ]
}

ib_set_link() {
    mlxlink -d "$1" -p 1 -a "$2" >/dev/null 2>&1
}

all_ib_bdfs() {
    local p bdf
    for p in /sys/bus/pci/devices/*; do
        bdf=$(basename "$p")
        is_ib_now "$bdf" || continue
        [ "$(sysfs_cat "$p/vendor" 2>/dev/null || true)" = "0x15b3" ] || continue
        sysfs_exists "$p/physfn" && continue
        printf '%s\n' "$bdf"
    done
}

add_cable_pair() {
    local a=$1 b=$2 key x
    if [[ "$a" > "$b" ]]; then
        key="$b,$a"
    else
        key="$a,$b"
    fi
    for x in "${PAIR_LIST[@]+"${PAIR_LIST[@]}"}"; do
        [ "$x" = "$key" ] && return 0
    done
    PAIR_LIST+=("$key")
}

pair_by_slot() {
    local d bdf slot p funcs ob
    declare -A SEEN_SLOT=()
    echo "按同一张卡的两个 function 配对"
    for d in /sys/class/infiniband/*; do
        sysfs_isdir "$d" || continue
        bdf=$(basename "$(timeout 5 readlink -f "$d/device")")
        slot=${bdf%.*}
        [ -n "${SEEN_SLOT[$slot]+x}" ] && continue
        SEEN_SLOT[$slot]=1
        funcs=()
        for p in /sys/bus/pci/devices/"${slot}".*/infiniband; do
            sysfs_isdir "$p" || continue
            ob=$(basename "$(dirname "$p")")
            is_ib_now "$ob" || continue
            funcs+=("$ob")
        done
        if [ "${#funcs[@]}" -eq 2 ]; then
            IFS=$'\n'
            funcs=($(printf '%s\n' "${funcs[@]}" | sort))
            unset IFS
            add_cable_pair "${funcs[0]}" "${funcs[1]}"
        else
            echo "跳过 $slot ：IB function 数量是 ${#funcs[@]}，需要恰好 2 个"
        fi
    done
}

# 用 mlxlink 关掉一个 IB 口，看本机另一个口是否掉到 LinkUp 以下。
discover_ib_cables() {
    local -a sources=("$@")
    local -a all=() bdf_l=() dev_l=() live=() before_c=()
    local -A skip=() used=()
    local bdf dev i j n peer had s want
    declare -g -A CABLE_PEER=()
    echo "按网线配对：关掉一个 IB 口，看本机另一个口是否掉线。两个口可以不在同一张卡。"
    while IFS= read -r bdf; do
        [ -n "$bdf" ] && all+=("$bdf")
    done < <(all_ib_bdfs)
    for bdf in "${all[@]}"; do
        [ -n "${skip[$bdf]+x}" ] && continue
        dev=$(ibdev_of "$bdf" 2>/dev/null || true)
        if [ -z "$dev" ]; then
            echo "$bdf 找不到 IB 设备，跳过"
            continue
        fi
        skip[$bdf]=1
        bdf_l+=("$bdf")
        dev_l+=("$dev")
    done
    if [ "${#bdf_l[@]}" -eq 0 ]; then
        return 0
    fi
    for i in "${!bdf_l[@]}"; do
        ib_phys_up "${bdf_l[$i]}" && live+=("$i")
    done
    for i in "${!bdf_l[@]}"; do
        want=0
        for s in "${sources[@]}"; do
            [ "$s" = "${bdf_l[$i]}" ] && want=1
        done
        [ "$want" -eq 1 ] || continue
        [ -n "${used[$i]+x}" ] && continue
        if ! ib_phys_up "${bdf_l[$i]}"; then
            echo "${bdf_l[$i]} ${dev_l[$i]} 没有链路，不参与配对"
            continue
        fi
        before_c=()
        for j in "${live[@]}"; do
            [ "$j" = "$i" ] && continue
            [ -n "${used[$j]+x}" ] && continue
            if ib_phys_up "${bdf_l[$j]}"; then
                before_c[$j]=1
            else
                before_c[$j]=0
            fi
        done
        if ! ib_set_link "${bdf_l[$i]}" DN; then
            echo "mlxlink 无法关掉 ${bdf_l[$i]}，改按同一张卡配对"
            restore_ib_probe
            return 1
        fi
        IB_HELD_DN+=("${bdf_l[$i]}")
        peer=""
        n=0
        for _t in $(seq 1 12); do
            n=0
            peer=""
            for j in "${live[@]}"; do
                [ "$j" = "$i" ] && continue
                [ -n "${used[$j]+x}" ] && continue
                had=${before_c[$j]:-0}
                if [ "$had" = "1" ] && ! ib_phys_up "${bdf_l[$j]}"; then
                    n=$((n + 1))
                    peer=$j
                fi
            done
            [ "$n" -ge 1 ] && break
            sleep 0.25
        done
        ib_set_link "${bdf_l[$i]}" UP || true
        IB_HELD_DN=()
        if [ "$n" -eq 1 ]; then
            for _t in $(seq 1 20); do
                ib_phys_up "${bdf_l[$i]}" && ib_phys_up "${bdf_l[$peer]}" && break
                sleep 0.25
            done
            used[$i]=1
            used[$peer]=1
            CABLE_PEER[${bdf_l[$i]}]=${bdf_l[$peer]}
            CABLE_PEER[${bdf_l[$peer]}]=${bdf_l[$i]}
            echo "配对 ${bdf_l[$i]} ${dev_l[$i]} <-> ${bdf_l[$peer]} ${dev_l[$peer]}"
        elif [ "$n" -eq 0 ]; then
            echo "${bdf_l[$i]} ${dev_l[$i]} 有链路，但对端不在本机"
        else
            echo "${bdf_l[$i]} ${dev_l[$i]} 关掉后有 ${n} 个口掉线，无法确定对端"
        fi
    done
    return 0
}

sources=()
need_discover=0
use_slot=0
if ! command -v mlxlink >/dev/null 2>&1; then
    echo "没有 mlxlink，IB 无法按网线确认跨卡连接，改为按同一张卡的两个口配对。跨卡请写 --bdf 本端,对端"
    use_slot=1
fi
if [ "$use_slot" -eq 0 ]; then
    if [ "${#BDF_ARGS[@]}" -eq 0 ]; then
        need_discover=1
        while IFS= read -r bdf; do
            [ -n "$bdf" ] && sources+=("$bdf")
        done < <(all_ib_bdfs)
    else
        for arg in "${BDF_ARGS[@]}"; do
            if [[ "$arg" != *,* ]]; then
                one=$(norm_bdf "$arg") || exit 1
                sources+=("$one")
                need_discover=1
            fi
        done
    fi
    if [ "$need_discover" -eq 1 ] && [ "${#sources[@]}" -gt 0 ]; then
        discover_ib_cables "${sources[@]}" || use_slot=1
    fi
fi
if [ "$use_slot" -eq 1 ] && [ "${#BDF_ARGS[@]}" -eq 0 ]; then
    pair_by_slot
elif [ "$use_slot" -eq 1 ]; then
    for arg in "${BDF_ARGS[@]}"; do
        if [[ "$arg" == *,* ]]; then
            left=$(norm_bdf "${arg%%,*}") || exit 1
            right=$(norm_bdf "${arg##*,}") || exit 1
            add_cable_pair "$left" "$right"
            echo "指定配对 ${left} <-> ${right}"
        else
            one=$(norm_bdf "$arg") || exit 1
            slot=${one%.*}
            other=""
            for p in /sys/bus/pci/devices/"${slot}".*/infiniband; do
                sysfs_isdir "$p" || continue
                ob=$(basename "$(dirname "$p")")
                [ "$ob" = "$one" ] && continue
                is_ib_now "$ob" || continue
                if [ -n "$other" ]; then
                    echo "$one 同槽 IB function 不止一个，请写成 --bdf ${one#0000:},<对端>" >&2
                    exit 1
                fi
                other=$ob
            done
            if [ -z "$other" ]; then
                echo "找不到 ${one} 的对端，请写成 --bdf ${one#0000:},<对端>" >&2
                exit 1
            fi
            add_cable_pair "$one" "$other"
        fi
    done
elif [ "${#BDF_ARGS[@]}" -eq 0 ]; then
    for bdf in "${sources[@]+"${sources[@]}"}"; do
        peer=${CABLE_PEER[$bdf]:-}
        [ -n "$peer" ] || continue
        add_cable_pair "$bdf" "$peer"
    done
else
    for arg in "${BDF_ARGS[@]}"; do
        if [[ "$arg" == *,* ]]; then
            left=$(norm_bdf "${arg%%,*}") || exit 1
            right=$(norm_bdf "${arg##*,}") || exit 1
            add_cable_pair "$left" "$right"
            echo "指定配对 ${left} <-> ${right}"
        else
            one=$(norm_bdf "$arg") || exit 1
            peer=${CABLE_PEER[$one]:-}
            if [ -z "$peer" ]; then
                echo "找不到 ${one} 在本机上的对端。请写成 --bdf ${one#0000:},<对端>" >&2
                exit 1
            fi
            add_cable_pair "$one" "$peer"
        fi
    done
fi

if [ "${#PAIR_LIST[@]}" -eq 0 ]; then
    echo "没有可测试的端口对"
    exit 1
fi

echo "===== 端口对 ====="
printf '  %s\n' "${PAIR_LIST[@]}"

init_ib

if [ "$MPS_MODE" = "512" ]; then
    echo "===== 设置 MaxPayload 512 ====="
    for spec in "${PAIR_LIST[@]}"; do
        apply_mps_bdf "${spec%%,*}" || exit 1
        apply_mps_bdf "${spec##*,}" || exit 1
    done
fi

RESULTS=()
PAIR_IDX=0

setup_side() {
    local bdf=$1 ns=$2 ipaddr=$3
    local dev ifn ons loc
    dev=$(ibdev_of "$bdf") || return 1
    loc=$(lookup_if "$bdf") || { echo "$bdf 找不到 IPoIB 网口"; return 1; }
    ons=${loc%% *}
    ifn=${loc##* }
    RESTORE_IF+=("$ifn")
    if ! cmd_limit 15 ip netns list | awk '{print $1}' | grep -qx "$ns"; then
        run_cmd ip netns add "$ns"
        CREATED_NS+=("$ns")
    fi
    run_cmd ip netns exec "$ns" ip link set lo up
    move_if "$ifn" "$ons" "$ns"
    run_cmd ip netns exec "$ns" ip addr flush dev "$ifn"
    run_cmd ip netns exec "$ns" ip addr add "${ipaddr}/24" dev "$ifn"
    run_cmd ip netns exec "$ns" ip link set "$ifn" up
    SIDE_DEV=$dev
    SIDE_IF=$ifn
    SIDE_FROM=$ons
}

ib_ctr() {
    local f="/sys/class/infiniband/$1/ports/1/counters/$2" v
    v=$(sysfs_cat "$f" 2>/dev/null || true)
    if [ -n "$v" ]; then
        printf '%s\n' "$v"
    fi
}

ib_err_total() {
    local dev=$1 f v s=0
    for f in port_rcv_errors port_xmit_discards link_downed port_rcv_remote_physical_errors; do
        v=$(ib_ctr "$dev" "$f")
        [[ "$v" =~ ^[0-9]+$ ]] || v=0
        s=$((s + v))
    done
    echo "$s"
}

# port_xmit_data 的单位是 4 字节。把这一段换成 Gb/s 追加到文件。
# stdout: 新基准时间 客户端计数 服务端计数 本段Gb/s。间隔不足 1 秒时最后一列为空。
ib_take_sample() {
    local file=$1 bi=$2 pns=$3 pc=$4 ps=$5 cdev=$6 sdev=$7 save=${8:-1}
    local now c s dc ds dt_ns gbps=""
    now=$(date +%s%N)
    c=$(ib_ctr "$cdev" port_xmit_data)
    s=$(ib_ctr "$sdev" port_xmit_data)
    [[ "$c" =~ ^[0-9]+$ ]] || return 1
    [[ "$s" =~ ^[0-9]+$ ]] || s=0
    [[ "$pc" =~ ^[0-9]+$ ]] || return 1
    [[ "$ps" =~ ^[0-9]+$ ]] || ps=0
    dt_ns=$((now - pns))
    dc=$((c - pc))
    [ "$dc" -lt 0 ] && dc=0
    ds=0
    if [ "$bi" = "1" ]; then
        ds=$((s - ps))
        [ "$ds" -lt 0 ] && ds=0
    fi
    if [ "$dt_ns" -ge 1000000000 ]; then
        gbps=$(awk -v w=$((dc + ds)) -v ns="$dt_ns" 'BEGIN{printf "%.2f", w * 32 / (ns/1e9) / 1e9}')
        if [ "$save" = "1" ]; then
            printf '%s\n' "$gbps" >> "$file"
        fi
    fi
    echo "$now $c $s $gbps"
}

run_one() {
    local tag=$1 sns=$2 sdev=$3 scpu=$4 sip=$5 cns=$6 cdev=$7 ccpu=$8 tool=$9 mode=${10} extra=${11} min=${12}
    local label="${tool#ib_}-${mode}"
    local dur=$DURATION
    if [ "${STRESS_NOW:-0}" = "1" ]; then
        dur=$STRESS_SEC
        label="${label}-stress"
    fi
    local srv_out cli_out
    srv_out=$(mktemp)
    cli_out=$(mktemp)
    echo
    echo "[${label}]"
    local -a ex=()
    if [ -n "$extra" ]; then
        read -r -a ex <<< "$extra"
    fi
    local -a show_srv show_cli srv_cmd cli_cmd
    show_srv=(ip netns exec "$sns" taskset -c "$scpu" "$tool" -d "$sdev" -F --report_gbits -s "$SIZE" -D "$dur" -p "$PORT")
    show_srv+=("${ex[@]+"${ex[@]}"}")
    show_cli=(ip netns exec "$cns" taskset -c "$ccpu" "$tool" -d "$cdev" -F --report_gbits -s "$SIZE" -D "$dur" -p "$PORT")
    show_cli+=("${ex[@]+"${ex[@]}"}" "$sip")
    srv_cmd=(stdbuf -oL -eL "${show_srv[@]}")
    cli_cmd=(stdbuf -oL -eL "${show_cli[@]}")
    "${srv_cmd[@]}" >"$srv_out" 2>&1 &
    SRV_PID=$!
    local i ready=0
    for i in $(seq 1 25); do
        if grep -q "Waiting for client" "$srv_out"; then
            ready=1
            break
        fi
        if ! kill -0 "$SRV_PID" 2>/dev/null; then
            break
        fi
        sleep 0.2
    done
    if [ "$ready" -ne 1 ]; then
        echo "服务端没有进入监听"
        cat "$srv_out"
        kill_server
        RESULTS+=("$(printf '%-18s  FAIL 服务端启动失败' "$label")")
        note_case name="$label" kind=bandwidth link="${sdev:-}/${cdev:-}" verdict=FAIL detail=服务端启动失败
        rm -f "$srv_out" "$cli_out"
        return
    fi
    local rc=0 sample_file="" err_before=0 bi=0 line prev_ns prev_c prev_s deadline
    if [ "$mode" = "bi" ]; then
        bi=1
    fi
    if [ "${STRESS_NOW:-0}" = "1" ]; then
        err_before=$(( $(ib_err_total "$sdev") + $(ib_err_total "$cdev") ))
        sample_file=$(mktemp)
        cmd_limit $((dur + 30)) "${cli_cmd[@]}" >"$cli_out" 2>&1 &
        CLI_PID=$!
        sleep 1
        prev_ns=$(date +%s%N)
        prev_c=$(ib_ctr "$cdev" port_xmit_data)
        prev_s=$(ib_ctr "$sdev" port_xmit_data)
        deadline=$(( $(date +%s) + dur + 40 ))
        while kill -0 "$CLI_PID" 2>/dev/null; do
            if [ "$(date +%s)" -ge "$deadline" ]; then
                echo "压测客户端超过 $((dur + 40))s 仍未退出，停止采样"
                kill "$CLI_PID" 2>/dev/null || true
                sleep 1
                kill -KILL "$CLI_PID" 2>/dev/null || true
                break
            fi
            sleep "$STRESS_INTERVAL"
            if ! kill -0 "$CLI_PID" 2>/dev/null; then
                break
            fi
            line=$(ib_take_sample "$sample_file" "$bi" "$prev_ns" "$prev_c" "$prev_s" "$cdev" "$sdev" || true)
            if [ -n "$line" ]; then
                read -r prev_ns prev_c prev_s _gbps <<< "$line"
            fi
        done
        wait_pid "$CLI_PID" $((dur + 40))
        rc=$?
        CLI_PID=""
    else
        cmd_limit $((dur + 30)) "${cli_cmd[@]}" >"$cli_out" 2>&1
        rc=$?
    fi
    wait_pid "$SRV_PID" 20 || true
    SRV_PID=""
    local bw iters rate qp txd rxd mtu
    bw=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {print $4; exit}' "$cli_out")
    iters=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {print $2; exit}' "$cli_out")
    rate=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {print $5; exit}' "$cli_out")
    qp=$(grab_field "$cli_out" "Number of qps")
    txd=$(grab_field "$cli_out" "TX depth")
    rxd=$(grab_field "$cli_out" "RX depth")
    mtu=$(grab_field "$cli_out" "Mtu")
    [ -n "$qp" ] || qp="-"
    [ -n "$txd" ] || txd="-"
    [ -n "$rxd" ] || rxd="-"
    [ -n "$mtu" ] || mtu="-"
    echo "参数: dev=${sdev}/${cdev}  cpu=${scpu}/${ccpu}  size=${SIZE}  duration=${dur}s  qp=${qp}  tx_depth=${txd}  rx_depth=${rxd}  mtu=${mtu}"
    if [ "${STRESS_NOW:-0}" = "1" ]; then
        local mn av mx n verdict err_after err_delta stats how
        err_after=$(( $(ib_err_total "$sdev") + $(ib_err_total "$cdev") ))
        err_delta=$((err_after - err_before))
        [ "$err_delta" -lt 0 ] && err_delta=0
        how="采样"
        stats=$(awk 'NF{n++; s+=$1; if(n==1||$1<mn) mn=$1; if(n==1||$1>mx) mx=$1} END{if(n) printf "%.2f %.2f %.2f %d", mn, s/n, mx, n}' "$sample_file")
        if [ -z "$stats" ]; then
            how="整段"
            stats=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {v=$4+0; n++; s+=v; if(n==1||v<mn) mn=v; if(n==1||v>mx) mx=v} END{if(n) printf "%.2f %.2f %.2f %d", mn, s/n, mx, n}' "$cli_out")
        fi
        if [ -z "$stats" ]; then
            echo "客户端没有压测结果, rc=$rc"
            cat "$cli_out"
            RESULTS+=("$(printf '%-18s  FAIL 无结果' "$label")")
            note_case name="$label" kind=stress link="${sdev}/${cdev}" verdict=FAIL detail=无结果
        else
            read -r mn av mx n <<< "$stats"
            verdict=PASS
            [ "$rc" -ne 0 ] && verdict=FAIL
            [ "$err_delta" -gt 0 ] && verdict=FAIL
            awk -v b="$mn" -v m="$min" 'BEGIN{exit !(b+0 >= m)}' || verdict=FAIL
            if [ "$how" = "采样" ]; then
                echo "结果: 采样 min/avg/max ${mn}/${av}/${mx} Gb/s  工具平均 ${bw:-无} Gb/s  样本=${n}  错误+${err_delta}  阈值 ${min}  ${verdict}"
            else
                echo "结果: 整段 min/avg/max ${mn}/${av}/${mx} Gb/s  样本=${n}  错误+${err_delta}  阈值 ${min}  ${verdict}  (端口计数器不可读)"
            fi
            RESULTS+=("$(printf '%-18s  %-6s  %4ss  min/avg/max %s/%s/%s Gb/s  错误+%s  %s (>=%s)' \
                "$label" "$SIZE" "$dur" "$mn" "$av" "$mx" "$err_delta" "$verdict" "$min")")
            note_case name="$label" kind=stress link="${sdev}/${cdev}" size="$SIZE" duration_s="$dur" min_gbps="$mn" avg_gbps="$av" max_gbps="$mx" tool_gbps="${bw:-}" samples="$n" errors="$err_delta" threshold="$min" verdict="$verdict"
        fi
        rm -f "$srv_out" "$cli_out" "$sample_file"
        return
    fi
    if [ -z "$bw" ]; then
        echo "客户端没有带宽结果, rc=$rc"
        cat "$cli_out"
        RESULTS+=("$(printf '%-14s  FAIL 无结果' "$label")")
        note_case name="$label" kind=bandwidth link="${sdev}/${cdev}" verdict=FAIL detail=无结果
    else
        local verdict
        verdict=$(awk -v b="$bw" -v m="$min" 'BEGIN{print (b+0 >= m) ? "PASS" : "FAIL"}')
        echo "结果: BW average ${bw} Gb/s  iterations=${iters}  MsgRate=${rate} Mpps  阈值 ${min}  ${verdict}"
        RESULTS+=("$(printf '%-14s  %-6s  %4ss  qp=%-2s tx=%-4s rx=%-4s mtu=%-8s  %8s Gb/s  %s (>=%s)' \
            "$label" "$SIZE" "$dur" "$qp" "$txd" "$rxd" "$mtu" "$bw" "$verdict" "$min")")
        note_case name="$label" kind=bandwidth link="${sdev}/${cdev}" size="$SIZE" duration_s="$dur" gbps="$bw" msg_rate="$rate" iterations="$iters" threshold="$min" verdict="$verdict" mtu="$mtu"
    fi
    rm -f "$srv_out" "$cli_out"
}

run_lat() {
    local tag=$1 sns=$2 sdev=$3 scpu=$4 sip=$5 cns=$6 cdev=$7 ccpu=$8 tool=$9 max=${10}
    local label="${tag}-${tool#ib_}"
    local srv_out cli_out
    srv_out=$(mktemp)
    cli_out=$(mktemp)
    echo
    echo "[${label}]"
    local -a show_srv show_cli srv_cmd cli_cmd
    show_srv=(ip netns exec "$sns" taskset -c "$scpu" "$tool" -d "$sdev" -F -s "$LAT_SIZE" -n "$LAT_ITERS" -p "$PORT")
    show_cli=(ip netns exec "$cns" taskset -c "$ccpu" "$tool" -d "$cdev" -F -s "$LAT_SIZE" -n "$LAT_ITERS" -p "$PORT" "$sip")
    srv_cmd=(stdbuf -oL -eL "${show_srv[@]}")
    cli_cmd=(stdbuf -oL -eL "${show_cli[@]}")
    "${srv_cmd[@]}" >"$srv_out" 2>&1 &
    SRV_PID=$!
    local i ready=0
    for i in $(seq 1 25); do
        if grep -q "Waiting for client" "$srv_out"; then
            ready=1
            break
        fi
        if ! kill -0 "$SRV_PID" 2>/dev/null; then
            break
        fi
        sleep 0.2
    done
    if [ "$ready" -ne 1 ]; then
        echo "服务端没有进入监听"
        cat "$srv_out"
        kill_server
        RESULTS+=("$(printf '%-14s  FAIL 服务端启动失败' "$label")")
        note_case name="$label" kind=latency link="${sdev:-}/${cdev:-}" verdict=FAIL detail=服务端启动失败
        rm -f "$srv_out" "$cli_out"
        return
    fi
    cmd_limit 600 "${cli_cmd[@]}" >"$cli_out" 2>&1
    local rc=$?
    wait_pid "$SRV_PID" 20 || true
    SRV_PID=""
    local col lat tmin tmax tavg qp txd mtu
    col=$(awk '/t_typical/ { for (i = 1; i <= NF; i++) if ($i ~ /t_typical/) { print i; exit } }' "$cli_out")
    [ -z "$col" ] && col=5
    lat=$(awk -v c="$col" -v sz="$LAT_SIZE" '$1 == sz { print $c; exit }' "$cli_out")
    tmin=$(awk -v sz="$LAT_SIZE" '$1 == sz { print $3; exit }' "$cli_out")
    tmax=$(awk -v sz="$LAT_SIZE" '$1 == sz { print $4; exit }' "$cli_out")
    tavg=$(awk -v sz="$LAT_SIZE" '$1 == sz { print $6; exit }' "$cli_out")
    qp=$(grab_field "$cli_out" "Number of qps")
    txd=$(grab_field "$cli_out" "TX depth")
    mtu=$(grab_field "$cli_out" "Mtu")
    [ -n "$qp" ] || qp="-"
    [ -n "$txd" ] || txd="-"
    [ -n "$mtu" ] || mtu="-"
    echo "参数: dev=${sdev}/${cdev}  cpu=${scpu}/${ccpu}  size=${LAT_SIZE}B  iters=${LAT_ITERS}  qp=${qp}  tx_depth=${txd}  mtu=${mtu}"
    if [ -z "$lat" ]; then
        echo "客户端没有时延结果, rc=$rc"
        cat "$cli_out"
        RESULTS+=("$(printf '%-14s  FAIL 无结果' "$label")")
        note_case name="$label" kind=latency link="${sdev}/${cdev}" verdict=FAIL detail=无结果
    else
        local verdict
        verdict=$(awk -v b="$lat" -v m="$max" 'BEGIN{print (b+0 <= m) ? "PASS" : "FAIL"}')
        echo "结果: t_min=${tmin}  t_typical=${lat}  t_avg=${tavg}  t_max=${tmax} usec  阈值 ${max}  ${verdict}"
        RESULTS+=("$(printf '%-14s  %sB x%-7s  qp=%-2s tx=%-4s mtu=%-8s  typical=%s usec  %s (<=%s)' \
            "$label" "$LAT_SIZE" "$LAT_ITERS" "$qp" "$txd" "$mtu" "$lat" "$verdict" "$max")")
        note_case name="$label" kind=latency link="${sdev}/${cdev}" t_min="$tmin" t_typical="$lat" t_avg="$tavg" t_max="$tmax" threshold="$max" verdict="$verdict" unit=usec
    fi
    rm -f "$srv_out" "$cli_out"
}

judge_ib_stress() {
    local label=$1 min=$2 rc=$3 bw=$4 sample_file=$5 cli_out=$6 sdev=$7 cdev=$8 err_before=$9
    local mn av mx n verdict err_after err_delta stats how
    err_after=$(( $(ib_err_total "$sdev") + $(ib_err_total "$cdev") ))
    err_delta=$((err_after - err_before))
    [ "$err_delta" -lt 0 ] && err_delta=0
    how="采样"
    stats=$(awk 'NF{n++; s+=$1; if(n==1||$1<mn) mn=$1; if(n==1||$1>mx) mx=$1} END{if(n) printf "%.2f %.2f %.2f %d", mn, s/n, mx, n}' "$sample_file")
    if [ -z "$stats" ]; then
        how="整段"
        stats=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {v=$4+0; n++; s+=v; if(n==1||v<mn) mn=v; if(n==1||v>mx) mx=v} END{if(n) printf "%.2f %.2f %.2f %d", mn, s/n, mx, n}' "$cli_out")
    fi
    if [ -z "$stats" ]; then
        echo "客户端没有压测结果, rc=$rc"
        cat "$cli_out"
        RESULTS+=("$(printf '%-18s  FAIL 无结果' "$label")")
        note_case name="$label" kind=stress link="${sdev}/${cdev}" verdict=FAIL detail=无结果
        return
    fi
    read -r mn av mx n <<< "$stats"
    verdict=PASS
    [ "$rc" -ne 0 ] && verdict=FAIL
    [ "$err_delta" -gt 0 ] && verdict=FAIL
    awk -v b="$mn" -v m="$min" 'BEGIN{exit !(b+0 >= m)}' || verdict=FAIL
    if [ "$how" = "采样" ]; then
        echo "结果: 采样 min/avg/max ${mn}/${av}/${mx} Gb/s  工具平均 ${bw:-无} Gb/s  样本=${n}  错误+${err_delta}  阈值 ${min}  ${verdict}"
    else
        echo "结果: 整段 min/avg/max ${mn}/${av}/${mx} Gb/s  样本=${n}  错误+${err_delta}  阈值 ${min}  ${verdict}  (端口计数器不可读)"
    fi
    RESULTS+=("$(printf '%-18s  %-6s  %4ss  min/avg/max %s/%s/%s Gb/s  错误+%s  %s (>=%s)' \
        "$label" "$SIZE" "$STRESS_SEC" "$mn" "$av" "$mx" "$err_delta" "$verdict" "$min")")
    local pidx=${label#p}
    pidx=${pidx%%-*}
    note_case name="$label" kind=stress link="${PAIR_BDF[$pidx]:-}" size="$SIZE" duration_s="$STRESS_SEC" min_gbps="$mn" avg_gbps="$av" max_gbps="$mx" tool_gbps="${bw:-}" samples="$n" errors="$err_delta" threshold="$min" verdict="$verdict" dev="${sdev}/${cdev}"
}

# 同一项带宽，所有已准备好的端口对同时打。每对用独立的 perftest 端口。
flow_ib_all() {
    local label=$1 tool=$2 mode=$3 extra=$4 which=$5
    local nready=${#STRESS_READY[@]}
    echo
    echo "===== 并行打流 ${label}  ${nready} 对端口  ${DURATION}s ====="
    local -a srv_pids=() srv_outs=() cli_outs=() ports=() ready=() cli_pids=()
    local -a show_srv=() show_cli=() ex=()
    local rec idx sns sdev scpu sip cns cdev ccpu uni wbi sbi
    local port i pid rc min any t srv_out cli_out
    local bw iters rate qp txd rxd mtu verdict
    STRESS_PIDS=()
    for rec in "${STRESS_READY[@]}"; do
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "$rec"
        port=$((PORT + idx))
        srv_out=$(mktemp)
        cli_out=$(mktemp)
        ex=()
        if [ -n "$extra" ]; then
            read -r -a ex <<< "$extra"
        fi
        show_srv=(ip netns exec "$sns" taskset -c "$scpu" "$tool" -d "$sdev" -F --report_gbits -s "$SIZE" -D "$DURATION" -p "$port")
        show_srv+=("${ex[@]+"${ex[@]}"}")
        stdbuf -oL -eL "${show_srv[@]}" >"$srv_out" 2>&1 &
        pid=$!
        srv_pids+=("$pid")
        STRESS_PIDS+=("$pid")
        srv_outs+=("$srv_out")
        cli_outs+=("$cli_out")
        ports+=("$port")
        ready+=(0)
        cli_pids+=("")
    done
    for t in $(seq 1 25); do
        any=1
        for i in "${!srv_pids[@]}"; do
            [ "${ready[$i]}" = "1" ] && continue
            if grep -q "Waiting for client" "${srv_outs[$i]}"; then
                ready[$i]=1
                continue
            fi
            if ! kill -0 "${srv_pids[$i]}" 2>/dev/null; then
                ready[$i]=2
                continue
            fi
            any=0
        done
        [ "$any" -eq 1 ] && break
        sleep 0.2
    done
    for i in "${!srv_pids[@]}"; do
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
        if [ "${ready[$i]}" = "1" ]; then
            continue
        fi
        echo "pair${idx} 服务端没有进入监听"
        cat "${srv_outs[$i]}"
        RESULTS+=("$(printf '%-16s  FAIL 服务端启动失败' "p${idx}-${label}")")
        note_case name="p${idx}-${label}" kind=stress verdict=FAIL detail=服务端启动失败
        kill_tree "${srv_pids[$i]}" TERM
        wait_pid "${srv_pids[$i]}" 20 || true
        ready[$i]=0
        rm -f "${srv_outs[$i]}" "${cli_outs[$i]}"
    done
    for i in "${!srv_pids[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
        ex=()
        if [ -n "$extra" ]; then
            read -r -a ex <<< "$extra"
        fi
        show_cli=(ip netns exec "$cns" taskset -c "$ccpu" "$tool" -d "$cdev" -F --report_gbits -s "$SIZE" -D "$DURATION" -p "${ports[$i]}")
        show_cli+=("${ex[@]+"${ex[@]}"}" "$sip")
        echo
        echo "[p${idx}-${label}]"
        cmd_limit $((DURATION + 30)) stdbuf -oL -eL "${show_cli[@]}" >"${cli_outs[$i]}" 2>&1 &
        cli_pids[$i]=$!
        STRESS_PIDS+=("${cli_pids[$i]}")
    done
    for i in "${!srv_pids[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        [ -n "${cli_pids[$i]}" ] || continue
        wait_pid "${cli_pids[$i]}" $((DURATION + 40))
        rc=$?
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
        case "$which" in
            wbi) min=$wbi ;;
            sbi) min=$sbi ;;
            *) min=$uni ;;
        esac
        bw=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {print $4; exit}' "${cli_outs[$i]}")
        iters=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {print $2; exit}' "${cli_outs[$i]}")
        rate=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {print $5; exit}' "${cli_outs[$i]}")
        qp=$(grab_field "${cli_outs[$i]}" "Number of qps")
        txd=$(grab_field "${cli_outs[$i]}" "TX depth")
        rxd=$(grab_field "${cli_outs[$i]}" "RX depth")
        mtu=$(grab_field "${cli_outs[$i]}" "Mtu")
        [ -n "$qp" ] || qp="-"
        [ -n "$txd" ] || txd="-"
        [ -n "$rxd" ] || rxd="-"
        [ -n "$mtu" ] || mtu="-"
        echo "参数: dev=${sdev}/${cdev}  cpu=${scpu}/${ccpu}  size=${SIZE}  duration=${DURATION}s  qp=${qp}  tx_depth=${txd}  rx_depth=${rxd}  mtu=${mtu}"
        if [ -z "$bw" ]; then
            echo "客户端没有带宽结果, rc=$rc"
            cat "${cli_outs[$i]}"
            RESULTS+=("$(printf '%-16s  FAIL 无结果' "p${idx}-${label}")")
            note_case name="p${idx}-${label}" kind=bandwidth link="${PAIR_BDF[$idx]:-}" dev="${sdev}/${cdev}" verdict=FAIL detail=无结果
        else
            verdict=$(awk -v b="$bw" -v m="$min" 'BEGIN{print (b+0 >= m) ? "PASS" : "FAIL"}')
            echo "结果: BW average ${bw} Gb/s  iterations=${iters}  MsgRate=${rate} Mpps  阈值 ${min}  ${verdict}"
            RESULTS+=("$(printf '%-16s  %-6s  %4ss  qp=%-2s tx=%-4s rx=%-4s mtu=%-8s  %8s Gb/s  %s (>=%s)' \
                "p${idx}-${label}" "$SIZE" "$DURATION" "$qp" "$txd" "$rxd" "$mtu" "$bw" "$verdict" "$min")")
            note_case name="p${idx}-${label}" kind=bandwidth link="${PAIR_BDF[$idx]:-}" dev="${sdev}/${cdev}" size="$SIZE" duration_s="$DURATION" gbps="$bw" msg_rate="$rate" iterations="$iters" threshold="$min" verdict="$verdict" mtu="$mtu"
        fi
        rm -f "${srv_outs[$i]}" "${cli_outs[$i]}"
    done
    kill_server
}

# 所有已准备好的端口对同时打同一种流。每对用独立的 perftest 端口。
stress_ib_all() {
    local label=$1 tool=$2 mode=$3 extra=$4 which=$5
    local nready=${#STRESS_READY[@]}
    echo
    echo "===== 同时压测 ${label}  ${nready} 对端口  ${STRESS_SEC}s ====="
    local -a srv_pids=() srv_outs=() cli_outs=() ports=() ready=() cli_pids=()
    local -a sample_files=() err_befores=() prev_ns=() prev_c=() prev_s=()
    local -a rec_ns=() rec_c=() rec_s=()
    local -a show_srv=() show_cli=() ex=()
    local rec idx sns sdev scpu sip cns cdev ccpu uni wbi sbi
    local port i pid rc min bi line any t srv_out cli_out bw gbps snap ticks save nsc cse sse deadline
    STRESS_PIDS=()
    bi=0
    [ "$mode" = "bi" ] && bi=1
    for rec in "${STRESS_READY[@]}"; do
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "$rec"
        port=$((PORT + idx))
        srv_out=$(mktemp)
        cli_out=$(mktemp)
        ex=()
        if [ -n "$extra" ]; then
            read -r -a ex <<< "$extra"
        fi
        show_srv=(ip netns exec "$sns" taskset -c "$scpu" "$tool" -d "$sdev" -F --report_gbits -s "$SIZE" -D "$STRESS_SEC" -p "$port")
        show_srv+=("${ex[@]+"${ex[@]}"}")
        stdbuf -oL -eL "${show_srv[@]}" >"$srv_out" 2>&1 &
        pid=$!
        srv_pids+=("$pid")
        STRESS_PIDS+=("$pid")
        srv_outs+=("$srv_out")
        cli_outs+=("$cli_out")
        ports+=("$port")
        ready+=(0)
        cli_pids+=("")
        sample_files+=("")
        err_befores+=(0)
        prev_ns+=("")
        prev_c+=("")
        prev_s+=("")
        rec_ns+=("")
        rec_c+=("")
        rec_s+=("")
    done
    for t in $(seq 1 25); do
        any=1
        for i in "${!srv_pids[@]}"; do
            [ "${ready[$i]}" = "1" ] && continue
            if grep -q "Waiting for client" "${srv_outs[$i]}"; then
                ready[$i]=1
                continue
            fi
            if ! kill -0 "${srv_pids[$i]}" 2>/dev/null; then
                ready[$i]=2
                continue
            fi
            any=0
        done
        [ "$any" -eq 1 ] && break
        sleep 0.2
    done
    for i in "${!srv_pids[@]}"; do
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
        if [ "${ready[$i]}" = "1" ]; then
            echo "pair${idx} ${sdev}/${cdev} 已监听端口 ${ports[$i]}"
            continue
        fi
        echo "pair${idx} 服务端没有进入监听"
        cat "${srv_outs[$i]}"
        RESULTS+=("$(printf '%-18s  FAIL 服务端启动失败' "p${idx}-${label}-stress")")
        kill_tree "${srv_pids[$i]}" TERM
        wait_pid "${srv_pids[$i]}" 20 || true
        ready[$i]=0
    done
    for i in "${!srv_pids[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
        case "$which" in
            wbi) min=$wbi ;;
            sbi) min=$sbi ;;
            *) min=$uni ;;
        esac
        err_befores[$i]=$(( $(ib_err_total "$sdev") + $(ib_err_total "$cdev") ))
        sample_files[$i]=$(mktemp)
        ex=()
        if [ -n "$extra" ]; then
            read -r -a ex <<< "$extra"
        fi
        show_cli=(ip netns exec "$cns" taskset -c "$ccpu" "$tool" -d "$cdev" -F --report_gbits -s "$SIZE" -D "$STRESS_SEC" -p "${ports[$i]}")
        show_cli+=("${ex[@]+"${ex[@]}"}" "$sip")
        echo "[p${idx}-${label}-stress] dev=${sdev}/${cdev} cpu=${scpu}/${ccpu} size=${SIZE} duration=${STRESS_SEC}s port=${ports[$i]} ${extra}"
        cmd_limit $((STRESS_SEC + 30)) stdbuf -oL -eL "${show_cli[@]}" >"${cli_outs[$i]}" 2>&1 &
        cli_pids[$i]=$!
        STRESS_PIDS+=("${cli_pids[$i]}")
    done
    if [ "$bi" = "1" ]; then
        say "流量: 每 1s 一行并写入日志，每 ${STRESS_INTERVAL}s 计入最低值，双向为两端发送合计"
    else
        say "流量: 每 1s 一行并写入日志，每 ${STRESS_INTERVAL}s 计入最低值，单向为客户端发送"
    fi
    sleep 1
    for i in "${!srv_pids[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        [ -n "${cli_pids[$i]}" ] || continue
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
        prev_ns[$i]=$(date +%s%N)
        prev_c[$i]=$(ib_ctr "$cdev" port_xmit_data)
        prev_s[$i]=$(ib_ctr "$sdev" port_xmit_data)
        rec_ns[$i]=${prev_ns[$i]}
        rec_c[$i]=${prev_c[$i]}
        rec_s[$i]=${prev_s[$i]}
    done
    ticks=0
    deadline=$(( $(date +%s) + STRESS_SEC + 40 ))
    while true; do
        any=0
        for i in "${!srv_pids[@]}"; do
            [ -n "${cli_pids[$i]}" ] || continue
            if kill -0 "${cli_pids[$i]}" 2>/dev/null; then
                any=1
            fi
        done
        [ "$any" -eq 1 ] || break
        if [ "$(date +%s)" -ge "$deadline" ]; then
            say "压测客户端超过 $((STRESS_SEC + 40))s 仍未退出，停止采样"
            for i in "${!srv_pids[@]}"; do
                [ -n "${cli_pids[$i]}" ] || continue
                kill "${cli_pids[$i]}" 2>/dev/null || true
            done
            sleep 1
            for i in "${!srv_pids[@]}"; do
                [ -n "${cli_pids[$i]}" ] || continue
                kill -KILL "${cli_pids[$i]}" 2>/dev/null || true
            done
            break
        fi
        sleep 1
        ticks=$((ticks + 1))
        save=0
        if [ $((ticks % STRESS_INTERVAL)) -eq 0 ]; then
            save=1
        fi
        snap=""
        for i in "${!srv_pids[@]}"; do
            [ -n "${cli_pids[$i]}" ] || continue
            kill -0 "${cli_pids[$i]}" 2>/dev/null || continue
            IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
            gbps=""
            line=$(ib_take_sample "${sample_files[$i]}" "$bi" "${prev_ns[$i]}" "${prev_c[$i]}" "${prev_s[$i]}" "$cdev" "$sdev" 0 || true)
            if [ -n "$line" ]; then
                read -r nsc cse sse gbps <<< "$line"
                prev_ns[$i]=$nsc
                prev_c[$i]=$cse
                prev_s[$i]=$sse
            fi
            if [ "$save" = "1" ]; then
                line=$(ib_take_sample "${sample_files[$i]}" "$bi" "${rec_ns[$i]}" "${rec_c[$i]}" "${rec_s[$i]}" "$cdev" "$sdev" 1 || true)
                if [ -n "$line" ]; then
                    read -r nsc cse sse _ <<< "$line"
                    rec_ns[$i]=$nsc
                    rec_c[$i]=$cse
                    rec_s[$i]=$sse
                fi
            fi
            if [ -n "$gbps" ]; then
                snap+=$(printf '  %s %7s Gb/s' "${PAIR_BDF[$idx]}" "$gbps")
            fi
        done
        if [ -n "$snap" ]; then
            say "流量 ${label}${snap}"
        fi
    done
    for i in "${!srv_pids[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        [ -n "${cli_pids[$i]}" ] || continue
        wait_pid "${cli_pids[$i]}" $((STRESS_SEC + 40))
        rc=$?
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "${STRESS_READY[$i]}"
        case "$which" in
            wbi) min=$wbi ;;
            sbi) min=$sbi ;;
            *) min=$uni ;;
        esac
        bw=$(awk '/^[[:space:]]*[0-9]+[[:space:]]+[0-9]+/ {print $4; exit}' "${cli_outs[$i]}")
        echo "[p${idx}-${label}-stress]"
        judge_ib_stress "p${idx}-${label}-stress" "$min" "$rc" "$bw" "${sample_files[$i]}" "${cli_outs[$i]}" "$sdev" "$cdev" "${err_befores[$i]}"
        rm -f "${srv_outs[$i]}" "${cli_outs[$i]}" "${sample_files[$i]}"
    done
    kill_server
}


for spec in "${PAIR_LIST[@]}"; do
    PAIR_IDX=$((PAIR_IDX + 1))
    left=${spec%%,*}
    right=${spec##*,}
    echo
    echo "===== pair${PAIR_IDX} ${left} <-> ${right} ====="
    if ! check_pcie_path "$left" || ! check_pcie_path "$right"; then
        echo "PCIe 链路未满速，跳过本对端口"
        RESULTS+=("pair${PAIR_IDX} PCIe FAIL")
        continue
    fi
    ldev=$(ibdev_of "$left") || { RESULTS+=("pair${PAIR_IDX} FAIL 无IB设备"); continue; }
    rdev=$(ibdev_of "$right") || { RESULTS+=("pair${PAIR_IDX} FAIL 无IB设备"); continue; }
    lst=$(port_state "$ldev")
    rst=$(port_state "$rdev")
    lrate=$(port_rate "$ldev")
    rrate=$(port_rate "$rdev")
    echo "$ldev $left state=$lst rate=${lrate}  $rdev $right state=$rst rate=${rrate}"
    if [ "$lst" != "Active" ] || [ "$rst" != "Active" ]; then
        echo "链路不是 Active"
        RESULTS+=("pair${PAIR_IDX} FAIL 链路未Active")
        continue
    fi
    if ! [[ "$lrate" =~ ^[0-9]+$ && "$rrate" =~ ^[0-9]+$ ]]; then
        echo "读不到数字速率"
        RESULTS+=("pair${PAIR_IDX} FAIL 速率未知")
        continue
    fi
    rate=$lrate
    [ "$rrate" -lt "$rate" ] && rate=$rrate
    UNI_MIN=$(awk -v r="$rate" 'BEGIN{printf "%.0f", r*0.95}')
    WRITE_BI_MIN=$(awk -v r="$rate" 'BEGIN{printf "%.0f", r*1.85}')
    SEND_BI_MIN=$(awk -v r="$rate" 'BEGIN{printf "%.0f", r*1.70}')
    scpu=$(pick_cpu "$left") || { RESULTS+=("pair${PAIR_IDX} FAIL CPU"); continue; }
    ccpu=$(pick_cpu "$right" "$scpu") || { RESULTS+=("pair${PAIR_IDX} FAIL CPU"); continue; }
    sns="ibperf_$$_${PAIR_IDX}a"
    cns="ibperf_$$_${PAIR_IDX}b"
    sip="100.1.${PAIR_IDX}.1"
    cip="100.1.${PAIR_IDX}.2"
    echo "临时命名空间 ${sns} ${sip} / ${cns} ${cip}"
    begin_pair_setup
    if ! setup_side "$left" "$sns" "$sip"; then
        RESULTS+=("pair${PAIR_IDX} FAIL 建命名空间")
        release_pair
        continue
    fi
    sdev=$SIDE_DEV
    if ! setup_side "$right" "$cns" "$cip"; then
        RESULTS+=("pair${PAIR_IDX} FAIL 建命名空间")
        release_pair
        continue
    fi
    cdev=$SIDE_DEV
    ping_ok=0
    for _try in $(seq 1 10); do
        if cmd_limit 15 ip netns exec "$cns" ping -c 1 -W 1 "$sip" >/dev/null; then
            ping_ok=1
            break
        fi
        sleep 0.5
    done
    if [ "$ping_ok" -ne 1 ]; then
        echo "ping ${sip} 失败"
        RESULTS+=("pair${PAIR_IDX} ping FAIL")
        release_pair
        continue
    fi
    # 512KB 大于这条短链路的带宽时延积，1 个 QP、默认队列深度就能打满。
    # -q 是 QP 数，-t/-r 是发送/接收队列深度，默认 128/512，这里不改。
    STRESS_READY+=("${PAIR_IDX}|${sns}|${sdev}|${scpu}|${sip}|${cns}|${cdev}|${ccpu}|${UNI_MIN}|${WRITE_BI_MIN}|${SEND_BI_MIN}")
    PAIR_BDF[$PAIR_IDX]="${left#0000:}-${sdev}<->${right#0000:}-${cdev}"
done

if [ "${#STRESS_READY[@]}" -eq 0 ]; then
    echo "没有可以打流的端口对"
else
    echo
    echo "===== 并行打流：${#STRESS_READY[@]} 对一起打 ====="
    flow_ib_all write-uni ib_write_bw uni "-q 1" uni
    flow_ib_all write-bi ib_write_bw bi "-q 1 -b" wbi
    flow_ib_all send-bi ib_send_bw bi "-q 1 -b" sbi
    for rec in "${STRESS_READY[@]}"; do
        IFS='|' read -r idx sns sdev scpu sip cns cdev ccpu uni wbi sbi <<< "$rec"
        run_lat "pair${idx}" "$sns" "$sdev" "$scpu" "$sip" "$cns" "$cdev" "$ccpu" \
            ib_write_lat "$LAT_WRITE_MAX"
        run_lat "pair${idx}" "$sns" "$sdev" "$scpu" "$sip" "$cns" "$cdev" "$ccpu" \
            ib_read_lat "$LAT_READ_MAX"
    done
    if [ "$STRESS_SEC" -gt 0 ]; then
        echo
        echo "===== 并行压测：${#STRESS_READY[@]} 对一起打流 ====="
        stress_ib_all write-uni ib_write_bw uni "-q 1" uni
        stress_ib_all write-bi ib_write_bw bi "-q 1 -b" wbi
        stress_ib_all send-bi ib_send_bw bi "-q 1 -b" sbi
    fi
    echo "网口已放回根命名空间"
    restore_moved
fi

echo
echo "===== 汇总 ====="
if [ "${#RESULTS[@]}" -eq 0 ]; then
    echo "没有测试结果"
else
    echo "测试            参数                                                         结果"
    printf '%s\n' "${RESULTS[@]}"
fi
echo "日志: $LOG"
write_json || exit 1
if [ "${#RESULTS[@]}" -eq 0 ]; then
    echo "没有测试结果"
    exit 1
fi
if printf '%s\n' "${RESULTS[@]+"${RESULTS[@]}"}" | grep -q FAIL; then
    exit 1
fi
summary_json="$(dirname "$LOG")/summary.json"
if [ -f "$summary_json" ] && grep -q '"verdict": "FAIL"' "$summary_json"; then
    exit 1
fi
if [ -f "${CASE_FILE:-}" ] && grep -q '"verdict": "FAIL"' "$CASE_FILE"; then
    exit 1
fi
exit 0
