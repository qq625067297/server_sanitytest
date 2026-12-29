#!/bin/bash
# 按 BDF 做以太网带宽和时延测试。带宽为 iperf3 TCP 单向/双向和 UDP 单向，时延为 sockperf。统一入口: perf_test.sh net
# 自动为两个口建立临时命名空间、配置地址。测完恢复 MTU，把网口放回根命名空间，并删除临时命名空间。
#
# 用法:
#   net_perf_test.sh                              # 按网线自动成对，不限网卡厂商
#   net_perf_test.sh --bdf 06:00.0                # 指定一个口，按网线找本机对端
#   net_perf_test.sh --bdf 06:00.0,08:00.0        # 显式指定一对，可以跨网卡
#   net_perf_test.sh --bdf 06:00.0 --bdf 08:00.0  # 每个口各自按网线找对端
#   net_perf_test.sh --proto tcp --duration 10 --mtu 9000 --parallel 8 --mps keep --stress 60
#   未指定 --parallel 时，打流前按链路速率选流数。未指定 --mtu 时，大包不通就改用 1500。--proto tcp 只跑 TCP，udp 只跑 UDP，默认 all。100Gb/s 及以上拆成多个 iperf3 进程。
#   --stress 秒数  功能测试后，所有端口对同时打流这么久，每 1 秒打印流量，每 5 秒采样计入最低值。TCP 最低值或 UDP 整段接收低于原阈值，或 UDP 丢包超过 1%，判 FAIL。0 表示不压测。
set -u

# setpci 卡在配置空间时不能死等。
setpci() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 5 setpci "$@"
    else
        cmd_limit 5 command setpci "$@"
    fi
}

# sysfs 读卡住时 5 秒内返回，避免整段测试死等。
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

ns_sysfs_cat() {
    local ns=$1 path=$2
    if [ "$ns" = "1" ]; then
        sysfs_cat "$path"
    elif command -v timeout >/dev/null 2>&1; then
        command timeout 5 ip netns exec "$ns" cat "$path"
    else
        cmd_limit 5 ip netns exec "$ns" cat "$path"
    fi
}

lspci() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 20 lspci "$@"
    else
        cmd_limit 20 command lspci "$@"
    fi
}

mlxconfig() {
    if command -v timeout >/dev/null 2>&1; then
        command timeout 20 mlxconfig "$@"
    else
        cmd_limit 20 command mlxconfig "$@"
    fi
}

# ip / ethtool / ss 探测卡住时按时返回。打流进程本身不走这里。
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
DURATION=10
MTU_MODE=9000
MPS_MODE=512
PARALLEL=8
PARALLEL_SET=0
MTU_USER=0
STRESS_SEC=0
PROTO=all
STRESS_INTERVAL=5
LAT_SIZE=64
LAT_TIME=10
# 直连时延的 p50。TCP/UDP 高于 IB，这里只拦明显异常。
LAT_TCP_MAX=20
LAT_UDP_MAX=15
PORT_BASE=5201
BDF_ARGS=()

usage() {
    sed -n '2,12p' "$0"
    exit 2
}

while [ $# -gt 0 ]; do
    case "$1" in
        --duration) DURATION=$2; shift 2 ;;
        --mtu) MTU_MODE=$2; MTU_USER=1; shift 2 ;;
        --parallel) PARALLEL=$2; PARALLEL_SET=1; shift 2 ;;
        --mps) MPS_MODE=$2; shift 2 ;;
        --stress) STRESS_SEC=$2; shift 2 ;;
        --proto) PROTO=$2; shift 2 ;;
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
if [ "$MTU_MODE" != "keep" ] && { ! [[ "$MTU_MODE" =~ ^[0-9]+$ ]] || [ "$MTU_MODE" -lt 1500 ]; }; then
    echo "--mtu 只能是 keep，或大于等于 1500 的整数"
    exit 2
fi
if ! [[ "$PARALLEL" =~ ^[0-9]+$ ]] || [ "$PARALLEL" -lt 1 ]; then
    echo "--parallel 必须是正整数"
    exit 2
fi
if ! [[ "$STRESS_SEC" =~ ^[0-9]+$ ]]; then
    echo "--stress 必须是大于等于 0 的整数秒"
    exit 2
fi
PROTO=$(printf '%s' "$PROTO" | tr 'A-Z' 'a-z')
if [ "$PROTO" != "all" ] && [ "$PROTO" != "tcp" ] && [ "$PROTO" != "udp" ]; then
    echo "--proto 只能是 all、tcp 或 udp"
    exit 2
fi
if [ "$MPS_MODE" != "512" ] && [ "$MPS_MODE" != "keep" ]; then
    echo "--mps 只能是 512 或 keep"
    exit 2
fi
if ! command -v iperf3 >/dev/null 2>&1; then
    echo "没有 iperf3，无法测试带宽"
    exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
    echo "没有 python3，无法解析 iperf3 结果"
    exit 1
fi
if ! cmd_limit 10 iperf3 --help 2>&1 | grep -q -- '--bidir'; then
    echo "iperf3 不支持 --bidir，需要 3.7 或更新版本"
    exit 1
fi
LAT_OK=1
if ! command -v sockperf >/dev/null 2>&1; then
    LAT_OK=0
fi

if [ -z "${_NET_PERF_WRAP:-}" ]; then
    # 允许入口注入 RUN_ID（当次 stamp），避免远端复用/mtime 兜底拉错目录
    RUN_ID="${RUN_ID:-net_$(date +%Y%m%d%H%M%S)}"
    RUNDIR="$(pwd)/logs/${RUN_ID}"
    mkdir -p "$RUNDIR"
    LOG="$RUNDIR/${RUN_ID}.log"
    : > "$LOG"
    export _NET_PERF_WRAP=1
    export NET_PERF_LOG="$LOG"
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
LOG=$NET_PERF_LOG
CASE_FILE=$(mktemp)

note_case() {
    command -v python3 >/dev/null 2>&1 || return 0
    cmd_limit 15 python3 - "$@" >> "$CASE_FILE" <<'PY'
import json, sys
num = {"gbps","min_gbps","avg_gbps","max_gbps","tool_gbps","threshold","loss_pct","t_min","t_typical","t_avg","t_max","samples","errors","duration_s","iterations","msg_rate","p50","forward_gbps","reverse_gbps"}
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
    else
        verdict=FAIL
    fi
    if ! command -v python3 >/dev/null 2>&1; then
        echo "没有 python3，未生成 summary.json 和 report.html"
        rm -f "$sumf"
        return 1
    fi
    if ! cmd_limit 60 python3 - "$CASE_FILE" "$sumf" "$out" "$page" net "$LOG" "$verdict" "$(hostname 2>/dev/null || echo unknown)" "${ORIG_ARGS[*]:-}" "$(cd "$(dirname "$0")" && pwd)/platform_info.py" "$(dirname "$LOG")/platform.json" <<'PY'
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
    return [c[k] for k in keys if k in c and c[k] not in ("", None)]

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
        if lat:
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
echo "协议: $PROTO"
collect_platform
if [ "$LAT_OK" -ne 1 ]; then
    echo "没有 sockperf，时延测试会跳过"
fi
if [ "$STRESS_SEC" -gt 0 ]; then
    echo "压测: 功能测试后所有端口对同时打流 ${STRESS_SEC}s，每 1s 打印流量并写入日志，每 ${STRESS_INTERVAL}s 采样计入最低值"
fi

SRV_PID=""
STRESS_NOW=0
STRESS_PIDS=()
STRESS_READY=()
STRESS_PROCS=()
NET_FLOW=()
FLOW_TAG=""
MARK_IF=0
MARK_NS=0
MARK_MTU=0
MARK_ETH=0
RESTORE_IF=()
RESTORE_MTU=()
CREATED_NS=()
IRQ_SAVE=()
ETH_SAVE=()
SYSCTL_SAVE=()
IRQB_WAS_ACTIVE=0
CPUFREQ_SAVE=()
DISCOVER_SAVED=()
DISCOVER_PROBE_IFS=()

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

ns_inode() {
    local ns=$1 f
    for f in "/run/netns/$ns" "/var/run/netns/$ns"; do
        if [ -e "$f" ]; then
            stat -c '%i' "$f"
            return 0
        fi
    done
    return 1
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

# ip netns exec 退出后，iperf3/sockperf 子进程可能还留在命名空间里。按 netns 把它们清掉。
signal_ns_tests() {
    local sig=$1 ns ino pid comm
    local pids=()
    for ns in "${CREATED_NS[@]+"${CREATED_NS[@]}"}"; do
        ino=$(ns_inode "$ns") || continue
        for pid in /proc/[0-9]*; do
            pid=${pid##*/}
            [ "$(readlink "/proc/$pid/ns/net" 2>/dev/null || true)" = "net:[$ino]" ] || continue
            comm=$(cat "/proc/$pid/comm" 2>/dev/null || true)
            case "$comm" in
                iperf3|sockperf) pids+=("$pid") ;;
            esac
        done
    done
    [ "${#pids[@]}" -eq 0 ] && return 1
    for pid in "${pids[@]}"; do
        kill "-$sig" "$pid" 2>/dev/null || true
    done
    return 0
}

kill_server() {
    local i alive stopped=0 sp
    if [ "${#STRESS_PIDS[@]}" -gt 0 ]; then
        for sp in "${STRESS_PIDS[@]}"; do
            [ -n "$sp" ] || continue
            kill_tree "$sp" TERM
            stopped=1
        done
        for sp in "${STRESS_PIDS[@]}"; do
            [ -n "$sp" ] || continue
            wait_pid "$sp" 20 || true
        done
        STRESS_PIDS=()
    fi
    if [ -n "${SRV_PID}" ] && kill -0 "$SRV_PID" 2>/dev/null; then
        stopped=1
    fi
    if signal_ns_tests 0; then
        stopped=1
    fi
    if [ -n "${SRV_PID}" ]; then
        kill_tree "$SRV_PID" TERM
    fi
    signal_ns_tests TERM || true
    for i in 1 2 3 4 5; do
        alive=0
        if [ -n "${SRV_PID}" ] && kill -0 "$SRV_PID" 2>/dev/null; then
            alive=1
        fi
        if signal_ns_tests 0; then
            alive=1
        fi
        [ "$alive" -eq 0 ] && break
        sleep 0.1
    done
    if [ -n "${SRV_PID}" ] && kill -0 "$SRV_PID" 2>/dev/null; then
        kill_tree "$SRV_PID" KILL
    fi
    signal_ns_tests KILL || true
    if [ -n "${SRV_PID}" ]; then
        wait_pid "$SRV_PID" 20 || true
    fi
    SRV_PID=""
    if [ "$stopped" -eq 1 ]; then
        echo "测试服务端已停止"
    fi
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
    local ns=$1 ifn=$2 i where
    for i in $(seq 1 40); do
        if [ "$ns" = "1" ]; then
            cmd_limit 10 ip link set "$ifn" up >/dev/null 2>&1 || true
            cmd_limit 10 ip link show "$ifn" 2>/dev/null | grep -q 'LOWER_UP' && return 0
        else
            cmd_limit 15 ip netns exec "$ns" ip link set "$ifn" up >/dev/null 2>&1 || true
            cmd_limit 15 ip netns exec "$ns" ip link show "$ifn" 2>/dev/null | grep -q 'LOWER_UP' && return 0
        fi
        sleep 0.5
    done
    where=$ns
    [ "$ns" = "1" ] && where="根命名空间"
    echo "$ifn 在 ${where} 没有 LOWER_UP"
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

restore_irq() {
    local item irq old
    if [ "${#IRQ_SAVE[@]}" -eq 0 ]; then
        return 0
    fi
    for item in "${IRQ_SAVE[@]}"; do
        irq=${item%% *}
        old=${item#* }
        echo "$old" > "/proc/irq/${irq}/smp_affinity_list" 2>/dev/null || true
    done
    IRQ_SAVE=()
}

restore_moved() {
    local i n src ifn item mtu kind a b
    kill_server
    restore_irq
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
        wait_lower_up 1 "$ifn" || true
    done
    for item in "${RESTORE_MTU[@]+"${RESTORE_MTU[@]}"}"; do
        ifn=${item%% *}
        mtu=${item##* }
        if cmd_limit 10 ip link show "$ifn" >/dev/null 2>&1; then
            cmd_limit 10 ip link set dev "$ifn" mtu "$mtu" >/dev/null 2>&1 || true
        fi
    done
    for item in "${ETH_SAVE[@]+"${ETH_SAVE[@]}"}"; do
        read -r ifn kind a b <<< "$item"
        cmd_limit 10 ip link show "$ifn" >/dev/null 2>&1 || continue
        case "$kind" in
            ring) cmd_limit 10 ethtool -G "$ifn" rx "$a" tx "$b" >/dev/null 2>&1 || true ;;
            channel) cmd_limit 10 ethtool -L "$ifn" combined "$a" >/dev/null 2>&1 || true ;;
            txq) cmd_limit 10 ip link set "$ifn" txqueuelen "$a" >/dev/null 2>&1 || true ;;
        esac
    done
    ETH_SAVE=()
    RESTORE_IF=()
    RESTORE_MTU=()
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
    MARK_MTU=${#RESTORE_MTU[@]}
    MARK_ETH=${#ETH_SAVE[@]}
}

# 只撤回这一对端口。压测要留着前面已经准备好的端口。
rollback_pair_setup() {
    local i ifn src ns item mtu kind a b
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
    if [ "${#RESTORE_MTU[@]}" -gt "$MARK_MTU" ]; then
        for item in "${RESTORE_MTU[@]:MARK_MTU}"; do
            ifn=${item%% *}
            mtu=${item##* }
            cmd_limit 10 ip link set dev "$ifn" mtu "$mtu" >/dev/null 2>&1 || true
        done
        if [ "$MARK_MTU" -eq 0 ]; then
            RESTORE_MTU=()
        else
            RESTORE_MTU=("${RESTORE_MTU[@]:0:MARK_MTU}")
        fi
    fi
    if [ "${#ETH_SAVE[@]}" -gt "$MARK_ETH" ]; then
        for item in "${ETH_SAVE[@]:MARK_ETH}"; do
            read -r ifn kind a b <<< "$item"
            cmd_limit 10 ip link show "$ifn" >/dev/null 2>&1 || continue
            case "$kind" in
                ring) cmd_limit 10 ethtool -G "$ifn" rx "$a" tx "$b" >/dev/null 2>&1 || true ;;
                channel) cmd_limit 10 ethtool -L "$ifn" combined "$a" >/dev/null 2>&1 || true ;;
                txq) cmd_limit 10 ip link set "$ifn" txqueuelen "$a" >/dev/null 2>&1 || true ;;
            esac
        done
        if [ "$MARK_ETH" -eq 0 ]; then
            ETH_SAVE=()
        else
            ETH_SAVE=("${ETH_SAVE[@]:0:MARK_ETH}")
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
    if [ "$STRESS_SEC" -gt 0 ]; then
        rollback_pair_setup
    else
        restore_moved
    fi
}

restore_discover_probe() {
    local ifn
    # 网口已经在临时命名空间里，必须从那个命名空间移回，根命名空间的 ip link 看不到它。
    for ifn in "${DISCOVER_PROBE_IFS[@]+"${DISCOVER_PROBE_IFS[@]}"}"; do
        cmd_limit 15 ip netns exec npdisc_a ip link set "$ifn" netns 1 >/dev/null 2>&1 || true
        cmd_limit 15 ip netns exec npdisc_b ip link set "$ifn" netns 1 >/dev/null 2>&1 || true
        cmd_limit 10 ip link set "$ifn" netns 1 >/dev/null 2>&1 || true
        cmd_limit 10 ip link set "$ifn" up >/dev/null 2>&1 || true
        if declare -F wait_carrier_is >/dev/null 2>&1; then
            wait_carrier_is "$ifn" 1 || true
        fi
    done
    DISCOVER_PROBE_IFS=()
    cmd_limit 15 ip netns delete npdisc_a >/dev/null 2>&1 || true
    cmd_limit 15 ip netns delete npdisc_b >/dev/null 2>&1 || true
}

restore_discover_links() {
    local item ifn st
    restore_discover_probe
    [ "${#DISCOVER_SAVED[@]}" -eq 0 ] && return 0
    for item in "${DISCOVER_SAVED[@]}"; do
        ifn=${item%% *}
        st=${item##* }
        cmd_limit 10 ip link set "$ifn" "$st" >/dev/null 2>&1 || true
    done
    DISCOVER_SAVED=()
}

on_exit() {
    restore_discover_links
    restore_moved
    if declare -F restore_host_core >/dev/null 2>&1; then
        restore_host_core
    fi
    if declare -F restore_cpus >/dev/null 2>&1; then
        restore_cpus
    fi
    if [ "$IRQB_WAS_ACTIVE" -eq 1 ]; then
        cmd_limit 15 systemctl start irqbalance >/dev/null 2>&1 || true
        IRQB_WAS_ACTIVE=0
    fi
}
trap on_exit EXIT
trap 'restore_discover_links; restore_moved; exit 130' INT
trap 'restore_discover_links; restore_moved; exit 143' TERM

if pgrep -x iperf3 >/dev/null || pgrep -x sockperf >/dev/null; then
    echo "已有 iperf3 / sockperf 在跑，先停掉再测"
    pgrep -a iperf3 || true
    pgrep -a sockperf || true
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

is_eth_now() {
    local bdf=$1 class d ll
    if is_ib_now "$bdf"; then
        return 1
    fi
    class=$(sysfs_cat "/sys/bus/pci/devices/$bdf/class" 2>/dev/null || true)
    [ "$class" = "0x020000" ] && return 0
    for d in /sys/bus/pci/devices/"$bdf"/infiniband/*; do
        sysfs_exists "$d/ports/1/link_layer" || continue
        ll=$(sysfs_cat "$d/ports/1/link_layer" 2>/dev/null || true)
        [ "$ll" = "Ethernet" ] && return 0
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

require_eth_mode() {
    local targets=() arg one slot bdf fn port cfg key val cfg_out
    local -A SEEN=() SETS=()
    local bad=0 unsupported=0 need_reboot=0

    add_target() {
        local b=$1
        [ -n "${SEEN[$b]+x}" ] && return 0
        SEEN[$b]=1
        targets+=("$b")
    }

    if [ "${#BDF_ARGS[@]}" -eq 0 ]; then
        return 0
    fi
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

    [ "${#targets[@]}" -eq 0 ] && return 0
    echo "===== 网卡模式 ====="
    for bdf in "${targets[@]}"; do
        if is_eth_now "$bdf"; then
            echo "$bdf  ETH"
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
            echo "$bdf  当前不是以太网模式，这张卡不支持 ${key}，不能切换链路类型"
            unsupported=1
        elif [[ "$val" == ETH* || "$val" == *"(2)"* ]]; then
            echo "$bdf  配置已是以太网，当前仍不是以太网模式，重启后生效"
            need_reboot=1
        else
            echo "$bdf  当前不是以太网模式${val:+（${key}=${val}）}"
            SETS[$cfg]="${SETS[$cfg]:-} ${key}=2"
        fi
    done
    if [ "$bad" -ne 0 ]; then
        if [ "$unsupported" -ne 0 ]; then
            echo "这张卡没有 LINK_TYPE，不能切换以太网和 IB。"
        fi
        if [ "${#SETS[@]}" -gt 0 ]; then
            echo "请把网卡切成以太网模式。mlxconfig 只写入下次启动配置，执行后需要重启才生效："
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

# 带宽进程绑到网卡所在 NUMA 的一组核。avoid 是对端已占用的最后一个 CPU 号。
pick_cpuset() {
    local bdf=$1 avoid=${2:-}
    local numa cpus=() c n width start i first last
    numa=$(numa_of "$bdf")
    if [ "$numa" = "-1" ]; then
        while IFS= read -r c; do
            [ -n "$c" ] && cpus+=("$c")
        done < <(lscpu -p=CPU | awk -F, '$1 !~ /^#/ {print $1}')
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
    # 100Gb/s 以上 8 个核打不满。节点够大时每口用 16 个核，两口仍落在同一 NUMA 上。
    if [ "$n" -ge 32 ]; then
        width=16
        start=0
    elif [ "$n" -ge 16 ]; then
        width=$((n / 2))
        start=0
    elif [ "$n" -ge 2 ]; then
        width=$((n / 2))
        start=0
    else
        width=1
        start=0
    fi
    if [ -n "$avoid" ]; then
        for i in "${!cpus[@]}"; do
            if [ "${cpus[$i]}" = "$avoid" ]; then
                start=$((i + 1))
                break
            fi
        done
    fi
    if [ $((start + width)) -gt "$n" ]; then
        echo "$bdf 所在 NUMA 没有足够 CPU 和对端错开" >&2
        return 1
    fi
    first=${cpus[$start]}
    last=${cpus[$((start + width - 1))]}
    if [ "$first" = "$last" ]; then
        echo "$first"
    else
        echo "${first}-${last}"
    fi
}

cpu_last() {
    local spec=$1
    if [[ "$spec" == *-* ]]; then
        echo "${spec##*-}"
    else
        echo "${spec%%,*}"
    fi
}

cpu_first() {
    echo "${1%%[-,]*}"
}

expand_cpu_list() {
    local spec=$1 part a b
    local -a parts=()
    IFS=',' read -ra parts <<< "${spec// /}"
    for part in "${parts[@]}"; do
        [ -n "$part" ] || continue
        if [[ "$part" == *-* ]]; then
            a=${part%%-*}
            b=${part##*-}
            seq "$a" "$b"
        else
            printf '%s\n' "$part"
        fi
    done
}

cpu_count() {
    expand_cpu_list "$1" | awk 'NF{n++} END{print n+0}'
}

# 没指定 --parallel 时，按链路速率决定打流条数，并且不超过绑到的核数。
streams_for_rate() {
    local mbps=$1 cpus=$2 gb n
    if [ "$PARALLEL_SET" -eq 1 ]; then
        echo "$PARALLEL"
        return
    fi
    gb=$(awk -v r="$mbps" 'BEGIN{printf "%.0f", r/1000}')
    if [ "$gb" -le 1 ]; then n=1
    elif [ "$gb" -le 10 ]; then n=2
    elif [ "$gb" -le 25 ]; then n=4
    elif [ "$gb" -le 50 ]; then n=4
    elif [ "$gb" -le 100 ]; then n=16
    else n=16
    fi
    if [ "$n" -gt "$cpus" ]; then
        n=$cpus
    fi
    [ "$n" -lt 1 ] && n=1
    echo "$n"
}

format_cpu_spec() {
    local -a cpus=("$@")
    local n=${#cpus[@]} i prev
    [ "$n" -ge 1 ] || return 1
    if [ "$n" -eq 1 ]; then
        echo "${cpus[0]}"
        return 0
    fi
    prev=${cpus[0]}
    for ((i = 1; i < n; i++)); do
        if [ "${cpus[$i]}" -ne $((prev + 1)) ]; then
            local IFS=','
            echo "${cpus[*]}"
            return 0
        fi
        prev=${cpus[$i]}
    done
    echo "${cpus[0]}-${cpus[$((n - 1))]}"
}

cpu_slice() {
    local spec=$1 idx=$2 n=$3
    local -a cpus=() picked=()
    local cpu total start end
    while IFS= read -r cpu; do
        [ -n "$cpu" ] && cpus+=("$cpu")
    done < <(expand_cpu_list "$spec")
    total=${#cpus[@]}
    [ "$total" -ge 1 ] || { echo "$spec"; return 0; }
    [ "$n" -gt "$total" ] && n=$total
    [ "$n" -lt 1 ] && n=1
    start=$((idx * total / n))
    end=$(((idx + 1) * total / n - 1))
    [ "$end" -lt "$start" ] && end=$start
    [ "$end" -ge "$total" ] && end=$((total - 1))
    local len=$((end - start + 1))
    picked=("${cpus[@]:start:len}")
    format_cpu_spec "${picked[@]}"
}

# 有空闲的兄弟线程时，iperf 绑到兄弟线程，中断留在原来这组物理核上。
app_sibling_set() {
    local spec=$1 cpu sib part other in_set c
    local -a cpus=() apps=() parts=()
    while IFS= read -r cpu; do
        [ -n "$cpu" ] && cpus+=("$cpu")
    done < <(expand_cpu_list "$spec")
    [ "${#cpus[@]}" -ge 1 ] || { echo "$spec"; return 0; }
    for cpu in "${cpus[@]}"; do
        sib=$(sysfs_cat "/sys/devices/system/cpu/cpu${cpu}/topology/thread_siblings_list" 2>/dev/null || echo "$cpu")
        sib=${sib// /}
        other=""
        IFS=',' read -ra parts <<< "$sib"
        for part in "${parts[@]}"; do
            [ -n "$part" ] || continue
            [ "$part" = "$cpu" ] && continue
            in_set=0
            for c in "${cpus[@]}"; do
                [ "$c" = "$part" ] && in_set=1
            done
            [ "$in_set" -eq 1 ] && continue
            other=$part
            break
        done
        if [ -z "$other" ]; then
            echo "$spec"
            return 0
        fi
        apps+=("$other")
    done
    format_cpu_spec "${apps[@]}"
}

streams_of_proc() {
    local streams=$1 procs=$2 idx=$3
    local base=$((streams / procs)) rem=$((streams % procs))
    if [ "$idx" -lt "$rem" ]; then
        echo $((base + 1))
    else
        echo "$base"
    fi
}

udp_mbps_slice() {
    local gb=$1 procs=$2 idx=$3
    # set -u：同一条 local 里后项引用前项会报 unbound，必须拆开赋值。
    local total base rem
    total=$((${gb:-0} * 1000))
    [ "$procs" -ge 1 ] || procs=1
    base=$((total / procs))
    rem=$((total % procs))
    if [ "$idx" -lt "$rem" ]; then
        echo $((base + 1))
    else
        echo "$base"
    fi
}

# 100Gb/s 以上一个 iperf3 进程打不满。separate=1 表示进程在兄弟线程上，一个核一个进程。
procs_for() {
    local gb=$1 streams=$2 cpus=$3 separate=$4 n=1
    if [ "$gb" -ge 100 ] && [ "$streams" -ge 2 ] && [ "$cpus" -ge 2 ]; then
        if [ "$separate" = "1" ]; then
            n=$cpus
        else
            n=$((cpus / 2))
            [ "$n" -lt 2 ] && n=2
        fi
        [ "$n" -gt "$streams" ] && n=$streams
        [ "$n" -gt 16 ] && n=16
        [ "$n" -lt 1 ] && n=1
    fi
    echo "$n"
}

pids_alive() {
    local p any=0
    for p in $1; do
        kill -0 "$p" 2>/dev/null && any=1
    done
    [ "$any" -eq 1 ]
}

nic_driver() {
    local ns=$1 ifn=$2 drv
    if [ "$ns" = "1" ]; then
        drv=$(basename "$(timeout 5 readlink -f "/sys/class/net/$ifn/device/driver" 2>/dev/null)" 2>/dev/null || true)
    else
        drv=$(timeout 5 ip netns exec "$ns" bash -c "basename \$(readlink -f /sys/class/net/$ifn/device/driver 2>/dev/null)" 2>/dev/null || true)
    fi
    printf '%s\n' "${drv:-?}"
}

eth_lines() {
    local ns=$1
    local runner='
for p in /sys/class/net/*; do
    timeout 5 test -e "$p/device" || continue
    [ "$(timeout 5 cat "$p/type" 2>/dev/null || true)" = "1" ] || continue
    echo "$(basename "$p") $(basename "$(timeout 5 readlink -f "$p/device")")"
done'
    if [ "$ns" = "1" ]; then
        bash -c "$runner"
    else
        cmd_limit 60 ip netns exec "$ns" bash -c "$runner"
    fi
}

lookup_if() {
    local want=$1 ns line
    line=$(eth_lines 1 | awk -v w="$want" '$2==w {print $1; exit}')
    if [ -n "$line" ]; then
        echo "1 $line"
        return 0
    fi
    for ns in $(cmd_limit 15 ip netns list | awk '{print $1}'); do
        line=$(eth_lines "$ns" | awk -v w="$want" '$2==w {print $1; exit}')
        if [ -n "$line" ]; then
            echo "$ns $line"
            return 0
        fi
    done
    return 1
}

read_mbps() {
    local ns=$1 ifn=$2 raw
    if [ "$ns" = "1" ]; then
        raw=$(sysfs_cat "/sys/class/net/$ifn/speed" 2>/dev/null || echo -1)
    else
        raw=$(ns_sysfs_cat "$ns" "/sys/class/net/$ifn/speed" 2>/dev/null || echo -1)
    fi
    if [[ "$raw" =~ ^[0-9]+$ ]] && [ "$raw" -ge 1000 ]; then
        echo "$raw"
        return 0
    fi
    return 1
}

ns_sysctl() {
    local ns=$1 key=$2 val=$3
    cmd_limit 15 ip netns exec "$ns" sysctl -w "${key}=${val}" >/dev/null 2>&1
}

# net.core.* 属于初始网络命名空间，新 netns 里没有这些文件。在根上改，退出时改回。
# UDP iperf3 使用 -w 16M，rmem/wmem_max 至少要到 16M，否则报 socket buffer size not set correctly。
apply_host_core() {
    local key val old
    for key in net.core.rmem_max net.core.wmem_max net.core.netdev_max_backlog net.core.netdev_budget; do
        old=$(cmd_limit 10 sysctl -n "$key" 2>/dev/null) || continue
        case "$key" in
            net.core.rmem_max|net.core.wmem_max) val=33554432 ;;  # 32M >= iperf3 -w 16M
            net.core.netdev_max_backlog) val=250000 ;;
            net.core.netdev_budget) val=600 ;;
        esac
        SYSCTL_SAVE+=("$key $old")
        cmd_limit 10 sysctl -w "${key}=${val}" >/dev/null 2>&1 || true
    done
}

restore_host_core() {
    local item key old
    [ "${#SYSCTL_SAVE[@]}" -eq 0 ] && return 0
    for item in "${SYSCTL_SAVE[@]}"; do
        key=${item%% *}
        old=${item#* }
        cmd_limit 10 sysctl -w "${key}=${old}" >/dev/null 2>&1 || true
    done
    SYSCTL_SAVE=()
}

boost_cpus() {
    local path gov
    CPUFREQ_SAVE=()
    for path in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor; do
        [ -f "$path" ] || continue
        gov=$(cat "$path" 2>/dev/null) || continue
        [ -n "$gov" ] || continue
        CPUFREQ_SAVE+=("$path $gov")
        echo performance > "$path" 2>/dev/null || true
    done
    for path in /sys/devices/system/cpu/cpu[0-9]*/cpufreq/energy_performance_preference; do
        [ -f "$path" ] || continue
        gov=$(cat "$path" 2>/dev/null) || continue
        [ -n "$gov" ] || continue
        CPUFREQ_SAVE+=("$path $gov")
        echo performance > "$path" 2>/dev/null || true
    done
    if [ "${#CPUFREQ_SAVE[@]}" -gt 0 ]; then
        echo "CPU 频率策略改为 performance，测完恢复"
    fi
}

restore_cpus() {
    local item path gov
    [ "${#CPUFREQ_SAVE[@]}" -eq 0 ] && return 0
    for item in "${CPUFREQ_SAVE[@]}"; do
        path=${item%% *}
        gov=${item#* }
        echo "$gov" > "$path" 2>/dev/null || true
    done
    CPUFREQ_SAVE=()
}

pin_nic_irqs() {
    local bdf=$1 cpuspec=$2 irq name num n=0 cpu old _num
    local -a cpus=() comps=() others=() order=()
    while IFS= read -r cpu; do
        [ -n "$cpu" ] && cpus+=("$cpu")
    done < <(expand_cpu_list "$cpuspec")
    local nc=${#cpus[@]}
    if [ "$nc" -lt 1 ]; then
        echo "IRQ ${bdf} 没有可绑定的 CPU"
        return 0
    fi
    while read -r irq name; do
        [ -n "$irq" ] || continue
        if [[ "$name" == *comp* ]]; then
            num=${name##*comp}
            num=${num%%[^0-9]*}
            [ -n "$num" ] || num=0
            comps+=("$(printf '%05d %s' "$num" "$irq")")
        else
            others+=("$irq")
        fi
    done < <(awk -v b="$bdf" 'index($0, b) { irq=$1; gsub(":", "", irq); print irq, $NF }' /proc/interrupts)
    if [ "${#comps[@]}" -gt 0 ]; then
        while read -r _num irq; do
            [ -n "$irq" ] && order+=("$irq")
        done < <(printf '%s\n' "${comps[@]}" | sort)
    fi
    if [ "${#others[@]}" -gt 0 ]; then
        order+=("${others[@]}")
    fi
    if [ "${#order[@]}" -eq 0 ]; then
        echo "IRQ ${bdf} 没有可绑定的中断"
        return 0
    fi
    for irq in "${order[@]}"; do
        [ -e "/proc/irq/${irq}/smp_affinity_list" ] || continue
        old=$(cat "/proc/irq/${irq}/smp_affinity_list" 2>/dev/null || true)
        [ -n "$old" ] || continue
        IRQ_SAVE+=("$irq $old")
        cpu=${cpus[$((n % nc))]}
        if echo "$cpu" > "/proc/irq/${irq}/smp_affinity_list" 2>/dev/null; then
            n=$((n + 1))
        fi
    done
    echo "IRQ ${bdf} -> ${cpuspec}  按完成队列分散 ${n} 个"
}

# 发送队列 i 绑到进程所用的第 i 个核。没有这个映射时，双向容易挤在少数核上。
steer_tx() {
    local ns=$1 ifn=$2 appspec=$3
    cmd_limit 15 ip netns exec "$ns" python3 - "$ifn" "$appspec" <<'PY'
import glob, os, sys
ifn, spec = sys.argv[1], sys.argv[2]
cpus = []
for part in spec.split(","):
    part = part.strip()
    if not part:
        continue
    if "-" in part:
        a, b = part.split("-", 1)
        cpus.extend(range(int(a), int(b) + 1))
    else:
        cpus.append(int(part))
qs = sorted(glob.glob("/sys/class/net/%s/queues/tx-*" % ifn), key=lambda p: int(p.rsplit("-", 1)[-1]))

def mask(cpu):
    groups = []
    v = 1 << cpu
    while v:
        groups.append("%08x" % (v & 0xffffffff))
        v >>= 32
    return ",".join(reversed(groups)) if groups else "0"

n = 0
for i, q in enumerate(qs):
    if not cpus:
        break
    try:
        open(os.path.join(q, "xps_cpus"), "w").write(mask(cpus[i % len(cpus)]))
        n += 1
    except OSError:
        break
print(n)
PY
}

# 队列和通道按硬件上限、绑核数量设置。原值记在 ETH_SAVE，网口回到根命名空间后改回。
tune_if() {
    local ns=$1 ifn=$2 want=$3
    local ring ch rxmax txmax rxcur txcur cmax ccur qlen use got
    TUNE_RING="-"
    TUNE_CH="-"
    TUNE_TXQ="-"
    qlen=$(ns_sysfs_cat "$ns" "/sys/class/net/$ifn/tx_queue_len" 2>/dev/null || echo 1000)
    ETH_SAVE+=("$ifn txq $qlen")
    cmd_limit 15 ip netns exec "$ns" ip link set "$ifn" txqueuelen 10000 >/dev/null 2>&1 || true
    TUNE_TXQ=10000
    if ! command -v ethtool >/dev/null 2>&1; then
        return 0
    fi
    if ! cmd_limit 15 ip netns exec "$ns" ethtool -K "$ifn" gro on gso on tso on rxhash on >/dev/null 2>&1; then
        cmd_limit 15 ip netns exec "$ns" ethtool -K "$ifn" gro on gso on tso on >/dev/null 2>&1 || true
    fi
    ring=$(cmd_limit 15 ip netns exec "$ns" ethtool -g "$ifn" 2>/dev/null | awk '
        /^Pre-set maximums:/ {s=1; next}
        /^Current hardware settings:/ {s=2; next}
        s==1 && $1=="RX:" && $2 ~ /^[0-9]+$/ {rxmax=$2}
        s==1 && $1=="TX:" && $2 ~ /^[0-9]+$/ {txmax=$2}
        s==2 && $1=="RX:" && $2 ~ /^[0-9]+$/ {rxcur=$2}
        s==2 && $1=="TX:" && $2 ~ /^[0-9]+$/ {txcur=$2}
        END {printf "%s %s %s %s\n", rxmax+0, txmax+0, rxcur+0, txcur+0}
    ')
    read -r rxmax txmax rxcur txcur <<< "$ring"
    if [ "${rxmax:-0}" -gt 0 ] && [ "${txmax:-0}" -gt 0 ]; then
        # 8192 这种满环在 200Gb/s 双向里会掉速，1024 已经够用。比这小的环再抬到上限。
        [ "$rxmax" -gt 1024 ] && rxmax=1024
        [ "$txmax" -gt 1024 ] && txmax=1024
        ETH_SAVE+=("$ifn ring ${rxcur:-0} ${txcur:-0}")
        cmd_limit 15 ip netns exec "$ns" ethtool -G "$ifn" rx "$rxmax" tx "$txmax" >/dev/null 2>&1 || true
        got=$(cmd_limit 15 ip netns exec "$ns" ethtool -g "$ifn" 2>/dev/null | awk '
            /^Current hardware settings:/ {s=1; next}
            s && $1=="RX:" && $2 ~ /^[0-9]+$/ {rx=$2}
            s && $1=="TX:" && $2 ~ /^[0-9]+$/ {tx=$2}
            END {if (rx+0 > 0 && tx+0 > 0) printf "%s/%s", rx, tx}
        ')
        TUNE_RING=${got:-${rxmax}/${txmax}}
    fi
    ch=$(cmd_limit 15 ip netns exec "$ns" ethtool -l "$ifn" 2>/dev/null | awk '
        /^Pre-set maximums:/ {s=1; next}
        /^Current hardware settings:/ {s=2; next}
        s==1 && $1=="Combined:" && $2 ~ /^[0-9]+$/ {mx=$2}
        s==2 && $1=="Combined:" && $2 ~ /^[0-9]+$/ {cur=$2}
        END {printf "%s %s\n", mx+0, cur+0}
    ')
    read -r cmax ccur <<< "$ch"
    use=$want
    if [ "${cmax:-0}" -gt 0 ]; then
        [ "$use" -gt "$cmax" ] && use=$cmax
        [ "$use" -lt 1 ] && use=1
        ETH_SAVE+=("$ifn channel ${ccur:-1}")
        cmd_limit 15 ip netns exec "$ns" ethtool -L "$ifn" combined "$use" >/dev/null 2>&1 || true
        got=$(cmd_limit 15 ip netns exec "$ns" ethtool -l "$ifn" 2>/dev/null | awk '
            /^Current hardware settings:/ {s=1; next}
            s && $1=="Combined:" && $2 ~ /^[0-9]+$/ {print $2; exit}
        ')
        TUNE_CH=${got:-$use}
    fi
}

hold_irqbalance() {
    if cmd_limit 15 systemctl is-active --quiet irqbalance 2>/dev/null; then
        cmd_limit 15 systemctl stop irqbalance >/dev/null 2>&1 || true
        IRQB_WAS_ACTIVE=1
        echo "irqbalance 已暂停，测完恢复"
    else
        echo "irqbalance 未运行"
    fi
}

shopt -s nullglob
PAIR_LIST=()
require_eth_mode

admin_is_up() {
    local flags
    flags=$(sysfs_cat "/sys/class/net/$1/flags" 2>/dev/null || echo 0)
    [ $((flags & 1)) -eq 1 ]
}

read_carrier() {
    local c
    c=$(sysfs_cat "/sys/class/net/$1/carrier" 2>/dev/null || echo 0)
    printf '%s\n' "$c"
}

wait_carrier_is() {
    local ifn=$1 want=$2 i c
    for i in $(seq 1 16); do
        c=$(read_carrier "$ifn")
        if [ "$want" = "1" ]; then
            [ "$c" = "1" ] && return 0
        else
            [ "$c" != "1" ] && return 0
        fi
        sleep 0.25
    done
    return 1
}

remember_link() {
    local ifn=$1 st=down
    admin_is_up "$ifn" && st=up
    DISCOVER_SAVED+=("$ifn $st")
}

all_eth_bdfs() {
    local p bdf
    for p in /sys/bus/pci/devices/*; do
        bdf=$(basename "$p")
        is_eth_now "$bdf" || continue
        sysfs_exists "$p/physfn" && continue
        printf '%s\n' "$bdf"
    done
}

list_ib_skipped() {
    local p bdf fn port cfg noted=0 key cfg_out
    for p in /sys/bus/pci/devices/*; do
        bdf=$(basename "$p")
        sysfs_exists "$p/physfn" && continue
        [ "$(sysfs_cat "$p/vendor" 2>/dev/null || true)" = "0x15b3" ] || continue
        is_ib_now "$bdf" || continue
        fn=${bdf##*.}
        port=$((16#$fn + 1))
        cfg="${bdf%.*}.0"
        sysfs_exists "/sys/bus/pci/devices/$cfg" || cfg=$bdf
        key="LINK_TYPE_P${port}"
        cfg_out=""
        if command -v mlxconfig >/dev/null 2>&1; then
            cfg_out=$(mlxconfig -d "$cfg" q 2>/dev/null || true)
        fi
        if [ "$noted" -eq 0 ]; then
            echo "以下口当前是 IB，不参与以太网打流。"
            noted=1
        fi
        if [ -n "$cfg_out" ] && ! printf '%s\n' "$cfg_out" | awk -v k="$key" '$1==k {found=1} END {exit !found}'; then
            echo "  跳过 $bdf    这张卡不支持 ${key}，不能切到以太网"
        else
            echo "  跳过 $bdf    mlxconfig -d $cfg -y set ${key}=2"
        fi
    done
    [ "$noted" -eq 1 ] && echo "  mlxconfig 写入后需要重启才生效"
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

# 两个口放进临时命名空间互 ping。关掉一端后对端 carrier 不掉时，用这个确认对端是否在本机。
ping_local_pair() {
    local a=$1 b=$2 t
    restore_discover_probe
    DISCOVER_PROBE_IFS=("$a" "$b")
    cmd_limit 15 ip netns add npdisc_a >/dev/null 2>&1 || { restore_discover_probe; return 1; }
    cmd_limit 15 ip netns add npdisc_b >/dev/null 2>&1 || { restore_discover_probe; return 1; }
    cmd_limit 10 ip link set "$a" netns npdisc_a >/dev/null 2>&1 || { restore_discover_probe; return 1; }
    cmd_limit 10 ip link set "$b" netns npdisc_b >/dev/null 2>&1 || { restore_discover_probe; return 1; }
    cmd_limit 15 ip netns exec npdisc_a ip link set lo up >/dev/null 2>&1 || true
    cmd_limit 15 ip netns exec npdisc_b ip link set lo up >/dev/null 2>&1 || true
    cmd_limit 15 ip netns exec npdisc_a ip addr add 100.253.0.1/30 dev "$a" >/dev/null 2>&1 || { restore_discover_probe; return 1; }
    cmd_limit 15 ip netns exec npdisc_b ip addr add 100.253.0.2/30 dev "$b" >/dev/null 2>&1 || { restore_discover_probe; return 1; }
    cmd_limit 15 ip netns exec npdisc_a ip link set "$a" up >/dev/null 2>&1 || true
    cmd_limit 15 ip netns exec npdisc_b ip link set "$b" up >/dev/null 2>&1 || true
    for t in 1 2 3 4; do
        if cmd_limit 15 ip netns exec npdisc_a ping -c 1 -W 1 100.253.0.2 >/dev/null 2>&1; then
            restore_discover_probe
            return 0
        fi
        sleep 0.3
    done
    restore_discover_probe
    return 1
}

# 关掉 sources 里的口，看本机还有哪个口掉线。对端可以在另一张卡上。
# 有的卡管理口保持链路，关掉一端后对端 carrier 仍是 1，这时再按本机互通找对端。
discover_cables() {
    local -a sources=("$@")
    local -a all=() bdf_l=() ifn_l=() live=() before_c=()
    local -A skip=() used=()
    local bdf loc ifn i j n peer had s want
    declare -g -A CABLE_PEER=()
    echo "按网线配对：关掉一个口，看本机另一个口是否掉线。两个口可以不在同一张卡。"
    if [ -n "${COMPANION_STOP_FILE:-}" ]; then
        all=("${sources[@]}")
    else
        while IFS= read -r bdf; do
            [ -n "$bdf" ] && all+=("$bdf")
        done < <(all_eth_bdfs)
    fi
    for bdf in "${all[@]}"; do
        [ -n "${skip[$bdf]+x}" ] && continue
        loc=$(lookup_if "$bdf" || true)
        if [ -z "$loc" ]; then
            echo "$bdf 找不到网口，跳过"
            continue
        fi
        if [ "${loc%% *}" != "1" ]; then
            echo "$bdf 不在根命名空间，跳过"
            continue
        fi
        ifn=${loc##* }
        skip[$bdf]=1
        remember_link "$ifn"
        if ! admin_is_up "$ifn"; then
            cmd_limit 10 ip link set "$ifn" up >/dev/null 2>&1 || true
        fi
        bdf_l+=("$bdf")
        ifn_l+=("$ifn")
    done
    if [ "${#ifn_l[@]}" -eq 0 ]; then
        restore_discover_links
        return 0
    fi
    for i in "${!ifn_l[@]}"; do
        wait_carrier_is "${ifn_l[$i]}" 1 || true
    done
    for i in "${!ifn_l[@]}"; do
        if [ "$(read_carrier "${ifn_l[$i]}")" = "1" ]; then
            live+=("$i")
        fi
    done
    for i in "${!ifn_l[@]}"; do
        want=0
        for s in "${sources[@]}"; do
            [ "$s" = "${bdf_l[$i]}" ] && want=1
        done
        [ "$want" -eq 1 ] || continue
        [ -n "${used[$i]+x}" ] && continue
        if [ "$(read_carrier "${ifn_l[$i]}")" != "1" ]; then
            echo "${bdf_l[$i]} ${ifn_l[$i]} 没有链路，不参与配对"
            continue
        fi
        before_c=()
        for j in "${live[@]}"; do
            [ "$j" = "$i" ] && continue
            [ -n "${used[$j]+x}" ] && continue
            before_c[$j]=$(read_carrier "${ifn_l[$j]}")
        done
        cmd_limit 10 ip link set "${ifn_l[$i]}" down >/dev/null 2>&1 || true
        wait_carrier_is "${ifn_l[$i]}" 0 || true
        peer=""
        n=0
        for _t in $(seq 1 12); do
            n=0
            peer=""
            for j in "${live[@]}"; do
                [ "$j" = "$i" ] && continue
                [ -n "${used[$j]+x}" ] && continue
                had=${before_c[$j]:-0}
                if [ "$had" = "1" ] && [ "$(read_carrier "${ifn_l[$j]}")" != "1" ]; then
                    n=$((n + 1))
                    peer=$j
                fi
            done
            [ "$n" -ge 1 ] && break
            sleep 0.25
        done
        cmd_limit 10 ip link set "${ifn_l[$i]}" up >/dev/null 2>&1 || true
        wait_carrier_is "${ifn_l[$i]}" 1 || true
        if [ "$n" -eq 1 ]; then
            wait_carrier_is "${ifn_l[$peer]}" 1 || true
            used[$i]=1
            used[$peer]=1
            CABLE_PEER[${bdf_l[$i]}]=${bdf_l[$peer]}
            CABLE_PEER[${bdf_l[$peer]}]=${bdf_l[$i]}
            echo "配对 ${bdf_l[$i]} ${ifn_l[$i]} <-> ${bdf_l[$peer]} ${ifn_l[$peer]}"
        elif [ "$n" -eq 0 ]; then
            peer=""
            n=0
            for j in "${live[@]}"; do
                [ "$j" = "$i" ] && continue
                [ -n "${used[$j]+x}" ] && continue
                [ "$(read_carrier "${ifn_l[$j]}")" = "1" ] || continue
                if ping_local_pair "${ifn_l[$i]}" "${ifn_l[$j]}"; then
                    n=$((n + 1))
                    peer=$j
                fi
            done
            if [ "$n" -eq 1 ]; then
                used[$i]=1
                used[$peer]=1
                CABLE_PEER[${bdf_l[$i]}]=${bdf_l[$peer]}
                CABLE_PEER[${bdf_l[$peer]}]=${bdf_l[$i]}
                echo "配对 ${bdf_l[$i]} ${ifn_l[$i]} <-> ${bdf_l[$peer]} ${ifn_l[$peer]}"
            elif [ "$n" -eq 0 ]; then
                echo "${bdf_l[$i]} ${ifn_l[$i]} 有链路，但对端不在本机"
            else
                echo "${bdf_l[$i]} ${ifn_l[$i]} 能和 ${n} 个口互通，无法确定对端"
            fi
        else
            echo "${bdf_l[$i]} ${ifn_l[$i]} 关掉后有 ${n} 个口掉线，无法确定对端"
        fi
    done
    restore_discover_links
}

sources=()
need_discover=0
if [ -n "${COMPANION_STOP_FILE:-}" ] && [ "${#BDF_ARGS[@]}" -lt 2 ]; then
    echo "伴随打流必须指定至少两个测试 BDF"
    exit 2
fi
if [ "${#BDF_ARGS[@]}" -eq 0 ]; then
    need_discover=1
    while IFS= read -r bdf; do
        [ -n "$bdf" ] && sources+=("$bdf")
    done < <(all_eth_bdfs)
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
    [ "${#BDF_ARGS[@]}" -eq 0 ] && list_ib_skipped
    discover_cables "${sources[@]}"
fi
if [ "${#BDF_ARGS[@]}" -eq 0 ]; then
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

if [ "$MPS_MODE" = "512" ]; then
    echo "===== 设置 MaxPayload 512 ====="
    for spec in "${PAIR_LIST[@]}"; do
        apply_mps_bdf "${spec%%,*}" || exit 1
        apply_mps_bdf "${spec##*,}" || exit 1
    done
fi

RESULTS=()
PAIR_IDX=0
NEXT_PORT=$PORT_BASE
hold_irqbalance
apply_host_core
boost_cpus

setup_side() {
    local bdf=$1 ns=$2 ipaddr=$3
    local ifn ons loc orig
    loc=$(lookup_if "$bdf") || { echo "$bdf 找不到以太网口"; return 1; }
    ons=${loc%% *}
    ifn=${loc##* }
    RESTORE_IF+=("$ifn")
    if ! cmd_limit 15 ip netns list | awk '{print $1}' | grep -qx "$ns"; then
        run_cmd ip netns add "$ns"
        CREATED_NS+=("$ns")
    fi
    run_cmd ip netns exec "$ns" ip link set lo up
    move_if "$ifn" "$ons" "$ns"
    orig=$(ns_sysfs_cat "$ns" "/sys/class/net/$ifn/mtu")
    RESTORE_MTU+=("$ifn $orig")
    run_cmd ip netns exec "$ns" ip addr flush dev "$ifn"
    if [ "$MTU_MODE" != "keep" ]; then
        run_cmd ip netns exec "$ns" ip link set "$ifn" mtu "$MTU_MODE"
    fi
    run_cmd ip netns exec "$ns" ip addr add "${ipaddr}/24" dev "$ifn"
    run_cmd ip netns exec "$ns" ip link set "$ifn" up
    ns_sysctl "$ns" net.core.rmem_max 33554432 || true
    ns_sysctl "$ns" net.core.wmem_max 33554432 || true
    ns_sysctl "$ns" net.ipv4.tcp_rmem "4096 87380 33554432" || true
    ns_sysctl "$ns" net.ipv4.tcp_wmem "4096 65536 33554432" || true
    ns_sysctl "$ns" net.ipv4.udp_rmem_min 8192 || true
    ns_sysctl "$ns" net.ipv4.udp_wmem_min 8192 || true
    ns_sysctl "$ns" net.ipv4.tcp_slow_start_after_idle 0 || true
    if command -v iptables >/dev/null 2>&1; then
        cmd_limit 15 ip netns exec "$ns" iptables -t raw -I PREROUTING -j CT --notrack >/dev/null 2>&1 || true
        cmd_limit 15 ip netns exec "$ns" iptables -t raw -I OUTPUT -j CT --notrack >/dev/null 2>&1 || true
    fi
    SIDE_IF=$ifn
}

wait_listen() {
    local ns=$1 port=$2 proto=$3 pid=${4:-${SRV_PID:-}} i
    for i in $(seq 1 25); do
        if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
            return 1
        fi
        if cmd_limit 15 ip netns exec "$ns" ss -H -l -n -u -t 2>/dev/null | awk -v p=":${port}" -v proto="$proto" '
            $1 == proto {
                for (i = 1; i <= NF; i++) {
                    if (length($i) >= length(p) && substr($i, length($i) - length(p) + 1) == p) found = 1
                }
            }
            END { exit !found }
        '; then
            return 0
        fi
        sleep 0.2
    done
    return 1
}

iperf_metrics() {
    cmd_limit 30 python3 - "$@" <<'PY'
import json, sys
kind = sys.argv[1]
files = sys.argv[2:]

def load(path):
    raw = open(path, encoding="utf-8", errors="replace").read()
    start = raw.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(raw[start:])
    except Exception:
        return {}

def gbps(obj):
    if not isinstance(obj, dict) or obj.get("bits_per_second") is None:
        return None
    return float(obj["bits_per_second"]) / 1e9

fwd = rev = 0.0
got = False
lost_pkts = pkts = 0.0
have_loss = False
for path in files:
    end = load(path).get("end") or {}
    if kind == "bi":
        # 客户端 --bidir：正向=sum_sent，反向=sum_received。
        # 勿优先用 sum_received_bidir_reverse+sum_received（易与 sent 口径不一致）。
        f = gbps(end.get("sum_sent"))
        r = gbps(end.get("sum_received"))
        if f is None:
            r = gbps(end.get("sum_received_bidir_reverse")) or r
            f = gbps(end.get("sum_received"))
        if f is not None or r is not None:
            got = True
            fwd += f or 0.0
            rev += r or 0.0
    else:
        g = gbps(end.get("sum_received"))
        if g is None:
            g = gbps(end.get("sum"))
        if g is not None:
            got = True
            fwd += g
        obj = end.get("sum") if isinstance(end.get("sum"), dict) else None
        if not isinstance(obj, dict) or obj.get("lost_packets") is None:
            alt = end.get("sum_received")
            if isinstance(alt, dict) and alt.get("lost_packets") is not None:
                obj = alt
        if isinstance(obj, dict) and obj.get("lost_packets") is not None and obj.get("packets") is not None:
            have_loss = True
            lost_pkts += float(obj["lost_packets"])
            pkts += float(obj["packets"])
if not got:
    print("\t\t")
elif kind == "bi":
    print("%.2f\t%.2f\t%.2f" % (fwd + rev, fwd, rev))
else:
    lp = ""
    if have_loss and pkts > 0:
        lp = "%.4f" % (100.0 * lost_pkts / pkts)
    elif have_loss:
        lp = "0.0000"
    print("%s\t%s\t" % ("%.2f" % fwd, lp))
PY
}

# 压测：跳过第一段（爬坡），输出 区间min 区间avg 区间max 整段带宽 丢包 n
iperf_stress() {
    cmd_limit 30 python3 - "$@" <<'PY'
import json, sys
kind = sys.argv[1]
files = sys.argv[2:]

def load(path):
    raw = open(path, encoding="utf-8", errors="replace").read()
    start = raw.find("{")
    if start < 0:
        return {}
    try:
        return json.loads(raw[start:])
    except Exception:
        return {}

def gbps(obj):
    if not isinstance(obj, dict) or obj.get("bits_per_second") is None:
        return None
    return float(obj["bits_per_second"]) / 1e9

def interval_gbps(iv):
    if kind == "bi":
        rev = gbps(iv.get("sum_bidir_reverse"))
        if rev:
            return (gbps(iv.get("sum")) or 0.0) + rev
        sent = gbps(iv.get("sum_sent"))
        recv = gbps(iv.get("sum_received"))
        if sent or recv:
            return (sent or 0.0) + (recv or 0.0)
        return gbps(iv.get("sum")) or 0.0
    return gbps(iv.get("sum"))

datas = [load(path) for path in files]
n = 0
for data in datas:
    n = max(n, len(data.get("intervals") or []))
vals = []
for i in range(n):
    total = 0.0
    anyv = False
    for data in datas:
        ivs = data.get("intervals") or []
        if i >= len(ivs) or not isinstance(ivs[i], dict):
            continue
        g = interval_gbps(ivs[i])
        if g is None:
            continue
        anyv = True
        total += g
    if anyv and not (kind == "bi" and total == 0.0):
        vals.append(total)
if len(vals) > 1:
    vals = vals[1:]
fwd = rev = 0.0
end_bw = None
lost_pkts = pkts = 0.0
have_loss = False
got = False
    for data in datas:
    end = data.get("end") or {}
    if kind == "bi":
        f = gbps(end.get("sum_sent"))
        r = gbps(end.get("sum_received"))
        if f is None:
            r = gbps(end.get("sum_received_bidir_reverse")) or r
            f = gbps(end.get("sum_received"))
        if f is not None or r is not None:
            got = True
            fwd += f or 0.0
            rev += r or 0.0
    else:
        g = gbps(end.get("sum_received"))
        if g is None:
            g = gbps(end.get("sum"))
        if g is not None:
            got = True
            fwd += g
        obj = end.get("sum") if isinstance(end.get("sum"), dict) else None
        if not isinstance(obj, dict) or obj.get("lost_packets") is None:
            alt = end.get("sum_received")
            if isinstance(alt, dict) and alt.get("lost_packets") is not None:
                obj = alt
        if isinstance(obj, dict) and obj.get("lost_packets") is not None and obj.get("packets") is not None:
            have_loss = True
            lost_pkts += float(obj["lost_packets"])
            pkts += float(obj["packets"])
if kind == "bi":
    end_bw = (fwd + rev) if got else None
    lp = None
else:
    end_bw = fwd if got else None
    lp = None
    if have_loss and pkts > 0:
        lp = 100.0 * lost_pkts / pkts
    elif have_loss:
        lp = 0.0
if not vals:
    mn = av = mx = None
else:
    mn, av, mx = min(vals), sum(vals) / len(vals), max(vals)

def fmt(v):
    return "" if v is None else "%.2f" % v

print("%s\t%s\t%s\t%s\t%s\t%d" % (
    fmt(mn), fmt(av), fmt(mx), fmt(end_bw),
    "" if lp is None else "%.4f" % lp, len(vals)))
PY
}

net_bytes() {
    local ns=$1 ifn=$2 name=$3 v
    v=$(ns_sysfs_cat "$ns" "/sys/class/net/${ifn}/statistics/${name}" 2>/dev/null || true)
    [[ "$v" =~ ^[0-9]+$ ]] || return 1
    printf '%s\n' "$v"
}

# 这一秒的网卡计数换成 Gb/s。stdout: 时间 客户端计数 服务端计数 Gb/s
# uni 只计客户端发送，bi 为两端发送合计，udp 只计服务端接收。
net_take_sample() {
    local mode=$1 sns=$2 sif=$3 cns=$4 cif=$5 pns=$6 pc=$7 ps=$8
    local now c s dc ds dt gbps=""
    now=$(date +%s%N)
    if [ "$mode" = "udp" ]; then
        c=0
        s=$(net_bytes "$sns" "$sif" rx_bytes) || return 1
    elif [ "$mode" = "bi" ]; then
        c=$(net_bytes "$cns" "$cif" tx_bytes) || return 1
        s=$(net_bytes "$sns" "$sif" tx_bytes) || s=0
    else
        c=$(net_bytes "$cns" "$cif" tx_bytes) || return 1
        s=0
    fi
    [[ "$pc" =~ ^[0-9]+$ ]] || pc=0
    [[ "$ps" =~ ^[0-9]+$ ]] || ps=0
    [[ "$pns" =~ ^[0-9]+$ ]] || return 1
    dc=$((c - pc))
    [ "$dc" -lt 0 ] && dc=0
    ds=$((s - ps))
    [ "$ds" -lt 0 ] && ds=0
    dt=$((now - pns))
    if [ "$dt" -ge 1000000000 ]; then
        gbps=$(awk -v b=$((dc + ds)) -v ns="$dt" 'BEGIN{printf "%.2f", b * 8 / (ns/1e9) / 1e9}')
    fi
    echo "$now $c $s $gbps"
}

run_bw() {
    local label=$1 sns=$2 sif=$3 scpu=$4 sip=$5 cns=$6 cif=$7 ccpu=$8 mode=$9 min=${10} udplen=${11:-}
    local dur=$DURATION
    if [ "${STRESS_NOW:-0}" = "1" ]; then
        dur=$STRESS_SEC
        label="${label}-stress"
    fi
    local procs=${PAIR_PROCS:-1}
    local p streams_i scpu_i ccpu_i port_i mbps_i alive wrc
    local -a srv_pids=() cli_pids=() cli_outs=() srv_outs=() ports_i=() cli=()
    [ "$procs" -lt 1 ] && procs=1
    echo
    echo "[${label}]"
    local extra=""
    if [ "$mode" = "udp" ]; then
        extra="udp len=${udplen} bitrate=${RATE_GBPS}G window=16M"
    elif [ "$mode" = "bi" ]; then
        extra="parallel=${PARALLEL} bidir"
    else
        extra="parallel=${PARALLEL}"
    fi
    if [ "$procs" -gt 1 ]; then
        extra="${extra} 进程=${procs}"
    fi
    if [ "${STRESS_NOW:-0}" = "1" ]; then
        extra="${extra} interval=${STRESS_INTERVAL}s"
    fi
    echo "参数: if=${sif}/${cif}  cpu=${scpu}/${ccpu}  mtu=${SIDE_MTU}  duration=${dur}s  ${extra}"
    for ((p = 0; p < procs; p++)); do
        port_i=$NEXT_PORT
        NEXT_PORT=$((NEXT_PORT + 1))
        scpu_i=$(cpu_slice "$scpu" "$p" "$procs")
        srv_outs+=("$(mktemp)")
        cli_outs+=("$(mktemp)")
        ports_i+=("$port_i")
        ip netns exec "$sns" taskset -c "$scpu_i" iperf3 -s -B "$sip" -p "$port_i" --one-off >"${srv_outs[$p]}" 2>&1 &
        srv_pids+=("$!")
    done
    SRV_PID=${srv_pids[0]}
    # iperf3 的控制通道始终是 TCP，UDP 数据口要等客户端连上才出现。
    for p in "${!srv_pids[@]}"; do
        if ! wait_listen "$sns" "${ports_i[$p]}" tcp "${srv_pids[$p]}"; then
            echo "服务端没有进入监听"
            cat "${srv_outs[$p]}"
            kill_server
            RESULTS+=("$(printf '%-12s  FAIL 服务端启动失败' "$label")")
            rm -f "${srv_outs[@]}" "${cli_outs[@]}"
            return
        fi
    done
    for ((p = 0; p < procs; p++)); do
        ccpu_i=$(cpu_slice "$ccpu" "$p" "$procs")
        streams_i=$(streams_of_proc "$PARALLEL" "$procs" "$p")
        [ "${streams_i:-0}" -lt 1 ] && streams_i=1
        cli=(cmd_limit $((dur + 30)) ip netns exec "$cns" taskset -c "$ccpu_i" iperf3 -c "$sip" -B "$cif_ip" -p "${ports_i[$p]}" -t "$dur" -J --connect-timeout 5000)
        if [ "$mode" = "udp" ]; then
            mbps_i=$(udp_mbps_slice "$RATE_GBPS" "$procs" "$p")
            cli+=(-u -b "${mbps_i}M" -l "$udplen" -w 16M)
        elif [ "$mode" = "bi" ]; then
            cli+=(-P "$streams_i" --bidir)
        else
            cli+=(-P "$streams_i")
        fi
        if [ "${STRESS_NOW:-0}" = "1" ]; then
            cli+=(-i "$STRESS_INTERVAL")
        fi
        "${cli[@]}" >"${cli_outs[$p]}" 2>&1 &
        cli_pids+=("$!")
    done
    local pns pc ps line gbps nsc cse sse deadline
    local -a samp_gbps=()
    sleep 1
    pns=$(date +%s%N)
    if [ "$mode" = "udp" ]; then
        ps=$(net_bytes "$sns" "$sif" rx_bytes || echo 0)
        pc=0
    elif [ "$mode" = "bi" ]; then
        pc=$(net_bytes "$cns" "$cif" tx_bytes || echo 0)
        ps=$(net_bytes "$sns" "$sif" tx_bytes || echo 0)
    else
        pc=$(net_bytes "$cns" "$cif" tx_bytes || echo 0)
        ps=0
    fi
    deadline=$(( $(date +%s) + dur + 40 ))
    while pids_alive "${cli_pids[*]}"; do
        if [ "$(date +%s)" -ge "$deadline" ]; then
            say "带宽客户端超过 $((dur + 40))s 仍未退出，停止采样"
            for p in "${cli_pids[@]}"; do
                kill "$p" 2>/dev/null || true
            done
            sleep 1
            for p in "${cli_pids[@]}"; do
                kill -KILL "$p" 2>/dev/null || true
            done
            break
        fi
        sleep 1
        pids_alive "${cli_pids[*]}" || break
        gbps=""
        line=$(net_take_sample "$mode" "$sns" "$sif" "$cns" "$cif" "$pns" "$pc" "$ps" || true)
        if [ -n "$line" ]; then
            read -r nsc cse sse gbps <<< "$line"
            pns=$nsc
            pc=$cse
            ps=$sse
        fi
        if [ -n "$gbps" ]; then
            samp_gbps+=("$gbps")
            if [ -n "$FLOW_TAG" ]; then
                say "流量 ${label}  ${FLOW_TAG}  ${gbps} Gb/s"
            fi
        fi
    done
    local rc=0
    for p in "${cli_pids[@]}"; do
        wait_pid "$p" $((dur + 40)) || { wrc=$?; [ "$rc" -eq 0 ] && rc=$wrc; }
    done
    kill_server
    # TCP：网卡秒采样跳过首点后取均值（与屏幕「流量」一致）；iperf 整段 JSON 含爬坡，双向常明显偏低。
    local nic_avg=""
    if [ "$mode" != "udp" ] && [ "${#samp_gbps[@]}" -ge 2 ]; then
        nic_avg=$(printf '%s\n' "${samp_gbps[@]:1}" | awk '{s+=$1; n++} END{if(n>0) printf "%.2f", s/n}')
    elif [ "$mode" != "udp" ] && [ "${#samp_gbps[@]}" -eq 1 ]; then
        nic_avg=$(awk -v v="${samp_gbps[0]}" 'BEGIN{printf "%.2f", v+0}')
    fi
    if [ "${STRESS_NOW:-0}" = "1" ]; then
        local parsed mn av mx bw loss n verdict kind=uni
        [ "$mode" = "bi" ] && kind=bi
        parsed=$(iperf_stress "$kind" "${cli_outs[@]}")
        mn=$(printf '%s' "$parsed" | awk -F'\t' '{print $1}')
        av=$(printf '%s' "$parsed" | awk -F'\t' '{print $2}')
        mx=$(printf '%s' "$parsed" | awk -F'\t' '{print $3}')
        bw=$(printf '%s' "$parsed" | awk -F'\t' '{print $4}')
        loss=$(printf '%s' "$parsed" | awk -F'\t' '{print $5}')
        n=$(printf '%s' "$parsed" | awk -F'\t' '{print $6}')
        if [ -z "$bw" ] || [ -z "$mn" ]; then
            echo "客户端没有压测结果, rc=$rc"
            cat "${cli_outs[@]}"
            RESULTS+=("$(printf '%-16s  FAIL 无结果' "$label")")
        else
            verdict=PASS
            [ "$rc" -ne 0 ] && verdict=FAIL
            if [ "$mode" != "udp" ]; then
                awk -v b="$mn" -v m="$min" 'BEGIN{exit !(b+0 >= m)}' || verdict=FAIL
            fi
            awk -v b="$bw" -v m="$min" 'BEGIN{exit !(b+0 >= m)}' || verdict=FAIL
            if [ "$mode" = "udp" ]; then
                if [ -z "$loss" ] || ! awk -v l="$loss" 'BEGIN{exit !(l+0 <= 1)}'; then
                    verdict=FAIL
                fi
                echo "结果: 发送 min/avg/max ${mn}/${av}/${mx} Gb/s  接收 ${bw} Gb/s  loss=${loss}%  样本=${n}  阈值 ${min} 且 loss<=1%  ${verdict}"
                RESULTS+=("$(printf '%-16s  %4ss  mtu=%-5s  发送 %s/%s/%s  接收 %s Gb/s  loss=%s%%  %s (>=%s, loss<=1%%)' \
                    "$label" "$dur" "$SIDE_MTU" "$mn" "$av" "$mx" "$bw" "$loss" "$verdict" "$min")")
                note_case name="$label" kind=stress link="${FLOW_TAG:-}" mode=udp duration_s="$dur" mtu="$SIDE_MTU" min_gbps="$mn" avg_gbps="$av" max_gbps="$mx" gbps="$bw" loss_pct="$loss" samples="$n" threshold="$min" verdict="$verdict"
            else
                echo "结果: 区间 min/avg/max ${mn}/${av}/${mx} Gb/s  整段 ${bw} Gb/s  样本=${n}  阈值 ${min}  ${verdict}"
                RESULTS+=("$(printf '%-16s  %4ss  P=%-3s mtu=%-5s  min/avg/max %s/%s/%s  整段 %s Gb/s  %s (>=%s)' \
                    "$label" "$dur" "$PARALLEL" "$SIDE_MTU" "$mn" "$av" "$mx" "$bw" "$verdict" "$min")")
                note_case name="$label" kind=stress link="${FLOW_TAG:-}" mode="$mode" duration_s="$dur" mtu="$SIDE_MTU" min_gbps="$mn" avg_gbps="$av" max_gbps="$mx" gbps="$bw" samples="$n" threshold="$min" verdict="$verdict"
            fi
        fi
        rm -f "${srv_outs[@]}" "${cli_outs[@]}"
        return
    fi
    local parsed bw a b loss verdict tool_bw=""
    if [ "$mode" = "bi" ]; then
        parsed=$(iperf_metrics bi "${cli_outs[@]}")
        tool_bw=${parsed%%$'\t'*}
        a=$(printf '%s' "$parsed" | awk -F'\t' '{print $2}')
        b=$(printf '%s' "$parsed" | awk -F'\t' '{print $3}')
        bw=${nic_avg:-$tool_bw}
    elif [ "$mode" = "udp" ]; then
        parsed=$(iperf_metrics uni "${cli_outs[@]}")
        bw=${parsed%%$'\t'*}
        loss=$(printf '%s' "$parsed" | awk -F'\t' '{print $2}')
    else
        parsed=$(iperf_metrics uni "${cli_outs[@]}")
        tool_bw=${parsed%%$'\t'*}
        loss=$(printf '%s' "$parsed" | awk -F'\t' '{print $2}')
        bw=${nic_avg:-$tool_bw}
    fi
    if [ -z "$bw" ]; then
        echo "客户端没有带宽结果, rc=$rc"
        cat "${cli_outs[@]}"
        RESULTS+=("$(printf '%-12s  FAIL 无结果' "$label")")
    else
        verdict=$(awk -v b="$bw" -v m="$min" 'BEGIN{print (b+0 >= m) ? "PASS" : "FAIL"}')
        if [ "$mode" = "udp" ] && [ -n "${loss}" ]; then
            if ! awk -v l="$loss" 'BEGIN{exit !(l+0 <= 1)}'; then
                verdict=FAIL
            fi
            echo "结果: BW average ${bw} Gb/s  loss=${loss}%  阈值 ${min} 且 loss<=1%  ${verdict}"
            RESULTS+=("$(printf '%-12s  %4ss  mtu=%-5s  %8s Gb/s  loss=%s%%  %s (>=%s, loss<=1%%)' \
                "$label" "$DURATION" "$SIDE_MTU" "$bw" "$loss" "$verdict" "$min")")
            note_case name="$label" kind=bandwidth link="${FLOW_TAG:-}" mode=udp duration_s="$DURATION" mtu="$SIDE_MTU" gbps="$bw" loss_pct="$loss" threshold="$min" verdict="$verdict"
        elif [ "$mode" = "bi" ]; then
            if [ -n "$nic_avg" ] && [ -n "$tool_bw" ]; then
                echo "结果: BW average ${bw} Gb/s  (网卡稳态; iperf 正向 ${a} / 反向 ${b} 合计 ${tool_bw})  阈值 ${min}  ${verdict}"
            else
                echo "结果: BW average ${bw} Gb/s  (正向 ${a} / 反向 ${b})  阈值 ${min}  ${verdict}"
            fi
            RESULTS+=("$(printf '%-12s  %4ss  P=%-3s mtu=%-5s  %8s Gb/s  %s (>=%s)' \
                "$label" "$DURATION" "$PARALLEL" "$SIDE_MTU" "$bw" "$verdict" "$min")")
            note_case name="$label" kind=bandwidth link="${FLOW_TAG:-}" mode=bi duration_s="$DURATION" mtu="$SIDE_MTU" gbps="$bw" forward_gbps="$a" reverse_gbps="$b" tool_gbps="$tool_bw" threshold="$min" verdict="$verdict"
        else
            if [ -n "$nic_avg" ] && [ -n "$tool_bw" ] && [ "$nic_avg" != "$tool_bw" ]; then
                echo "结果: BW average ${bw} Gb/s  (网卡稳态; iperf ${tool_bw})  阈值 ${min}  ${verdict}"
            else
                echo "结果: BW average ${bw} Gb/s  阈值 ${min}  ${verdict}"
            fi
            RESULTS+=("$(printf '%-12s  %4ss  P=%-3s mtu=%-5s  %8s Gb/s  %s (>=%s)' \
                "$label" "$DURATION" "$PARALLEL" "$SIDE_MTU" "$bw" "$verdict" "$min")")
            note_case name="$label" kind=bandwidth link="${FLOW_TAG:-}" mode=uni duration_s="$DURATION" mtu="$SIDE_MTU" gbps="$bw" threshold="$min" verdict="$verdict"
        fi
    fi
    rm -f "${srv_outs[@]}" "${cli_outs[@]}"
}

run_lat() {
    local label=$1 sns=$2 sif=$3 scpu=$4 sip=$5 cns=$6 cif=$7 ccpu=$8 proto=$9 max=${10}
    local port=$NEXT_PORT
    NEXT_PORT=$((NEXT_PORT + 1))
    local srv_out cli_out
    srv_out=$(mktemp)
    cli_out=$(mktemp)
    echo
    echo "[${label}]"
    if [ "$LAT_OK" -ne 1 ]; then
        echo "结果: 未安装 sockperf，跳过"
        RESULTS+=("$(printf '%-12s  SKIP 无 sockperf' "$label")")
        rm -f "$srv_out" "$cli_out"
        return
    fi
    local -a tcpflag=()
    local ssproto=udp
    if [ "$proto" = "tcp" ]; then
        tcpflag=(--tcp)
        ssproto=tcp
    fi
    local lcpu rcpu
    lcpu=$(cpu_first "$scpu")
    rcpu=$(cpu_first "$ccpu")
    echo "参数: if=${sif}/${cif}  cpu=${lcpu}/${rcpu}  size=${LAT_SIZE}B  duration=${LAT_TIME}s  proto=${proto}"
    ip netns exec "$sns" taskset -c "$lcpu" sockperf sr -i "$sip" -p "$port" "${tcpflag[@]+"${tcpflag[@]}"}" >"$srv_out" 2>&1 &
    SRV_PID=$!
    if ! wait_listen "$sns" "$port" "$ssproto"; then
        echo "服务端没有进入监听"
        cat "$srv_out"
        kill_server
        RESULTS+=("$(printf '%-12s  FAIL 服务端启动失败' "$label")")
        rm -f "$srv_out" "$cli_out"
        return
    fi
    cmd_limit $((LAT_TIME + 20)) ip netns exec "$cns" taskset -c "$rcpu" sockperf pp -i "$sip" -p "$port" -m "$LAT_SIZE" -t "$LAT_TIME" "${tcpflag[@]+"${tcpflag[@]}"}" >"$cli_out" 2>&1
    local rc=$?
    kill_server
    local p50 avg tmin tmax verdict
    p50=$(awk '/percentile 50/ {v=$NF} END{print v}' "$cli_out")
    avg=$(awk '/Summary: Latency is/ {print $(NF-1); exit}' "$cli_out")
    tmin=$(awk '/<MIN> observation/ {print $NF; exit}' "$cli_out")
    tmax=$(awk '/<MAX> observation/ {print $NF; exit}' "$cli_out")
    [ -n "$p50" ] || p50=$avg
    if [ -z "$p50" ]; then
        echo "客户端没有时延结果, rc=$rc"
        cat "$cli_out"
        RESULTS+=("$(printf '%-12s  FAIL 无结果' "$label")")
    else
        verdict=$(awk -v b="$p50" -v m="$max" 'BEGIN{print (b+0 <= m) ? "PASS" : "FAIL"}')
        echo "结果: min=${tmin:-?}  p50=${p50}  avg=${avg:-?}  max=${tmax:-?} usec  阈值 ${max}  ${verdict}"
        RESULTS+=("$(printf '%-12s  %sB x%ss  p50=%s usec  %s (<=%s)' \
            "$label" "$LAT_SIZE" "$LAT_TIME" "$p50" "$verdict" "$max")")
        note_case name="$label" kind=latency link="${FLOW_TAG:-}" p50="$p50" t_min="${tmin:-}" t_avg="${avg:-}" t_max="${tmax:-}" threshold="$max" verdict="$verdict" unit=usec
    fi
    rm -f "$srv_out" "$cli_out"
}

judge_net_stress() {
    local label=$1 mode=$2 min=$3 mtu=$4 rc=$5 src=$6
    local parsed mn av mx bw loss n verdict kind=uni f
    local -a files=()
    [ "$mode" = "bi" ] && kind=bi
    if [ -d "$src" ]; then
        for f in "$src"/c*.json; do
            [ -e "$f" ] && files+=("$f")
        done
    elif [ -n "$src" ]; then
        files+=("$src")
    fi
    if [ "${#files[@]}" -eq 0 ]; then
        parsed=$'\t\t\t\t\t'
    else
        parsed=$(iperf_stress "$kind" "${files[@]}")
    fi
    mn=$(printf '%s' "$parsed" | awk -F'\t' '{print $1}')
    av=$(printf '%s' "$parsed" | awk -F'\t' '{print $2}')
    mx=$(printf '%s' "$parsed" | awk -F'\t' '{print $3}')
    bw=$(printf '%s' "$parsed" | awk -F'\t' '{print $4}')
    loss=$(printf '%s' "$parsed" | awk -F'\t' '{print $5}')
    n=$(printf '%s' "$parsed" | awk -F'\t' '{print $6}')
    if [ -z "$bw" ] || [ -z "$mn" ]; then
        echo "客户端没有压测结果, rc=$rc"
        cat "${files[@]}"
        RESULTS+=("$(printf '%-18s  FAIL 无结果' "$label")")
        return
    fi
    verdict=PASS
    [ "$rc" -ne 0 ] && verdict=FAIL
    if [ "$mode" != "udp" ]; then
        awk -v b="$mn" -v m="$min" 'BEGIN{exit !(b+0 >= m)}' || verdict=FAIL
    fi
    awk -v b="$bw" -v m="$min" 'BEGIN{exit !(b+0 >= m)}' || verdict=FAIL
    if [ "$mode" = "udp" ]; then
        if [ -z "$loss" ] || ! awk -v l="$loss" 'BEGIN{exit !(l+0 <= 1)}'; then
            verdict=FAIL
        fi
        echo "结果: 发送 min/avg/max ${mn}/${av}/${mx} Gb/s  接收 ${bw} Gb/s  loss=${loss}%  样本=${n}  阈值 ${min} 且 loss<=1%  ${verdict}"
        RESULTS+=("$(printf '%-18s  %4ss  mtu=%-5s  发送 %s/%s/%s  接收 %s Gb/s  loss=%s%%  %s (>=%s, loss<=1%%)' \
            "$label" "$STRESS_SEC" "$mtu" "$mn" "$av" "$mx" "$bw" "$loss" "$verdict" "$min")")
        local pidx=${label#p}
        pidx=${pidx%%-*}
        note_case name="$label" kind=stress link="${NET_FLOW[$pidx]:-}" mode=udp duration_s="$STRESS_SEC" mtu="$mtu" min_gbps="$mn" avg_gbps="$av" max_gbps="$mx" gbps="$bw" loss_pct="$loss" samples="$n" threshold="$min" verdict="$verdict"
    else
        echo "结果: 区间 min/avg/max ${mn}/${av}/${mx} Gb/s  整段 ${bw} Gb/s  样本=${n}  阈值 ${min}  ${verdict}"
        RESULTS+=("$(printf '%-18s  %4ss  P=%-3s mtu=%-5s  min/avg/max %s/%s/%s  整段 %s Gb/s  %s (>=%s)' \
            "$label" "$STRESS_SEC" "$streams" "$mtu" "$mn" "$av" "$mx" "$bw" "$verdict" "$min")")
        local pidx=${label#p}
        pidx=${pidx%%-*}
        note_case name="$label" kind=stress link="${NET_FLOW[$pidx]:-}" mode="$mode" duration_s="$STRESS_SEC" mtu="$mtu" min_gbps="$mn" avg_gbps="$av" max_gbps="$mx" gbps="$bw" samples="$n" threshold="$min" verdict="$verdict"
    fi
}

# 所有已准备好的端口对同时打同一种流。记录字段用 | 分隔。
stress_net_all() {
    local label=$1 mode=$2
    local nready=${#STRESS_READY[@]}
    echo
    echo "===== 同时压测 ${label}  ${nready} 对端口  ${STRESS_SEC}s ====="
    local -a workdirs=() ready=() cli_pids=() cli=() prev_ns=() prev_c=() prev_s=()
    local rec idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams procs
    local port i pid rc min extra p nproc streams_i scpu_i ccpu_i mbps_i cpids workdir ok wrc
    local nsc cse sse gbps snap any line pns deadline
    STRESS_PIDS=()
    for rec in "${STRESS_READY[@]}"; do
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "$rec"
        procs=${STRESS_PROCS[$idx]:-1}
        [ "$procs" -lt 1 ] && procs=1
        workdir=$(mktemp -d)
        workdirs+=("$workdir")
        ready+=(0)
        cli_pids+=("")
        prev_ns+=("")
        prev_c+=("")
        prev_s+=("")
        ok=1
        for ((p = 0; p < procs; p++)); do
            port=$NEXT_PORT
            NEXT_PORT=$((NEXT_PORT + 1))
            scpu_i=$(cpu_slice "$scpu" "$p" "$procs")
            echo "$port" > "$workdir/port$p"
            ip netns exec "$sns" taskset -c "$scpu_i" iperf3 -s -B "$sip" -p "$port" --one-off >"$workdir/s$p.log" 2>&1 &
            pid=$!
            STRESS_PIDS+=("$pid")
            if ! wait_listen "$sns" "$port" tcp "$pid"; then
                echo "pair${idx} 服务端没有进入监听"
                cat "$workdir/s$p.log"
                ok=0
                break
            fi
        done
        i=$((${#workdirs[@]} - 1))
        if [ "$ok" -eq 1 ]; then
            ready[$i]=1
            echo "pair${idx} ${sif}/${cif} 已监听 ${procs} 个进程"
        else
            RESULTS+=("$(printf '%-18s  FAIL 服务端启动失败' "p${idx}-${label}-stress")")
        fi
    done
    for i in "${!workdirs[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
        procs=${STRESS_PROCS[$idx]:-1}
        [ "$procs" -lt 1 ] && procs=1
        nproc=$procs
        cpids=""
        extra="interval=${STRESS_INTERVAL}s"
        for ((p = 0; p < nproc; p++)); do
            port=$(cat "${workdirs[$i]}/port$p")
            ccpu_i=$(cpu_slice "$ccpu" "$p" "$nproc")
            streams_i=$(streams_of_proc "$streams" "$nproc" "$p")
            [ "${streams_i:-0}" -lt 1 ] && streams_i=1
            cli=(cmd_limit $((STRESS_SEC + 30)) ip netns exec "$cns" taskset -c "$ccpu_i" iperf3 -c "$sip" -B "$cip" -p "$port" -t "$STRESS_SEC" -J --connect-timeout 5000 -i "$STRESS_INTERVAL")
            if [ "$mode" = "udp" ]; then
                mbps_i=$(udp_mbps_slice "$rate" "$nproc" "$p")
                cli+=(-u -b "${mbps_i}M" -l "$udplen" -w 16M)
            elif [ "$mode" = "bi" ]; then
                cli+=(-P "$streams_i" --bidir)
            else
                cli+=(-P "$streams_i")
            fi
            "${cli[@]}" >"${workdirs[$i]}/c${p}.json" 2>&1 &
            pid=$!
            STRESS_PIDS+=("$pid")
            cpids+="$pid "
        done
        cli_pids[$i]=$cpids
        if [ "$mode" = "udp" ]; then
            extra="udp len=${udplen} bitrate=${rate}G window=16M 进程=${nproc} ${extra}"
        elif [ "$mode" = "bi" ]; then
            extra="parallel=${streams} bidir 进程=${nproc} ${extra}"
        else
            extra="parallel=${streams} 进程=${nproc} ${extra}"
        fi
        echo "[p${idx}-${label}-stress] if=${sif}/${cif} cpu=${scpu}/${ccpu} mtu=${mtu} duration=${STRESS_SEC}s ${extra}"
    done
    if [ "$mode" = "udp" ]; then
        say "流量: 每 1s 一行并写入日志，UDP 为服务端接收"
    elif [ "$mode" = "bi" ]; then
        say "流量: 每 1s 一行并写入日志，双向为两端发送合计"
    else
        say "流量: 每 1s 一行并写入日志，TCP 单向为客户端发送"
    fi
    sleep 1
    for i in "${!workdirs[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        [ -n "${cli_pids[$i]}" ] || continue
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
        prev_ns[$i]=$(date +%s%N)
        if [ "$mode" = "udp" ]; then
            prev_s[$i]=$(net_bytes "$sns" "$sif" rx_bytes || echo 0)
            prev_c[$i]=0
        elif [ "$mode" = "bi" ]; then
            prev_c[$i]=$(net_bytes "$cns" "$cif" tx_bytes || echo 0)
            prev_s[$i]=$(net_bytes "$sns" "$sif" tx_bytes || echo 0)
        else
            prev_c[$i]=$(net_bytes "$cns" "$cif" tx_bytes || echo 0)
            prev_s[$i]=0
        fi
    done
    deadline=$(( $(date +%s) + STRESS_SEC + 40 ))
    while true; do
        any=0
        for i in "${!workdirs[@]}"; do
            [ -n "${cli_pids[$i]}" ] || continue
            if pids_alive "${cli_pids[$i]}"; then
                any=1
            fi
        done
        [ "$any" -eq 1 ] || break
        if [ "$(date +%s)" -ge "$deadline" ]; then
            say "压测客户端超过 $((STRESS_SEC + 40))s 仍未退出，停止采样"
            for i in "${!workdirs[@]}"; do
                for pid in ${cli_pids[$i]}; do
                    kill "$pid" 2>/dev/null || true
                done
            done
            sleep 1
            for i in "${!workdirs[@]}"; do
                for pid in ${cli_pids[$i]}; do
                    kill -KILL "$pid" 2>/dev/null || true
                done
            done
            break
        fi
        sleep 1
        snap=""
        local flowing=0
        for i in "${!workdirs[@]}"; do
            [ -n "${cli_pids[$i]}" ] || continue
            pids_alive "${cli_pids[$i]}" || continue
            IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
            gbps=""
            line=$(net_take_sample "$mode" "$sns" "$sif" "$cns" "$cif" "${prev_ns[$i]}" "${prev_c[$i]}" "${prev_s[$i]}" || true)
            if [ -n "$line" ]; then
                read -r nsc cse sse gbps <<< "$line"
                prev_ns[$i]=$nsc
                prev_c[$i]=$cse
                prev_s[$i]=$sse
            fi
            if [ -n "$gbps" ]; then
                snap+=$(printf '  %s %7s Gb/s' "${NET_FLOW[$idx]}" "$gbps")
                if [[ "$gbps" =~ [1-9] ]]; then flowing=$((flowing + 1)); fi
            fi
        done
        if [ -n "$snap" ]; then
            say "流量 ${label}${snap}"
        fi
        if [ -n "${COMPANION_STOP_FILE:-}" ] && [ "$flowing" -eq "$nready" ]; then
            touch "${COMPANION_STOP_FILE}.net"
        fi
    done
    for i in "${!workdirs[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        rc=0
        for pid in ${cli_pids[$i]}; do
            wait_pid "$pid" $((STRESS_SEC + 40)) || { wrc=$?; [ "$rc" -eq 0 ] && rc=$wrc; }
        done
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
        min=$uni
        [ "$mode" = "bi" ] && min=$bi
        echo "[p${idx}-${label}-stress]"
        judge_net_stress "p${idx}-${label}-stress" "$mode" "$min" "$mtu" "$rc" "${workdirs[$i]}"
        rm -rf "${workdirs[$i]}"
    done
    kill_server
}

# 混载期间保持双向 TCP 不断流，收到停止文件后再收尾判定。
stress_net_until_stop() {
    local label=tcp-bi mode=bi
    local nready=${#STRESS_READY[@]}
    echo
    echo "===== 混载持续压测 ${label}  ${nready} 对端口 ====="
    local -a workdirs=() ready=() cli_pids=() cli=() prev_ns=() prev_c=() prev_s=()
    local rec idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams procs
    local port i pid rc min p nproc streams_i scpu_i ccpu_i cpids workdir ok wrc
    local nsc cse sse gbps snap any line
    STRESS_PIDS=()
    for rec in "${STRESS_READY[@]}"; do
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "$rec"
        procs=${STRESS_PROCS[$idx]:-1}
        [ "$procs" -lt 1 ] && procs=1
        workdir=$(mktemp -d)
        workdirs+=("$workdir")
        ready+=(0)
        cli_pids+=("")
        prev_ns+=("")
        prev_c+=("")
        prev_s+=("")
        ok=1
        for ((p = 0; p < procs; p++)); do
            port=$NEXT_PORT
            NEXT_PORT=$((NEXT_PORT + 1))
            scpu_i=$(cpu_slice "$scpu" "$p" "$procs")
            echo "$port" > "$workdir/port$p"
            ip netns exec "$sns" taskset -c "$scpu_i" iperf3 -s -B "$sip" -p "$port" >"$workdir/s$p.log" 2>&1 &
            pid=$!
            STRESS_PIDS+=("$pid")
            if ! wait_listen "$sns" "$port" tcp "$pid"; then
                echo "pair${idx} 服务端没有进入监听"
                cat "$workdir/s$p.log"
                ok=0
                break
            fi
        done
        i=$((${#workdirs[@]} - 1))
        if [ "$ok" -eq 1 ]; then
            ready[$i]=1
        else
            RESULTS+=("$(printf '%-18s  FAIL 服务端启动失败' "p${idx}-${label}-stress")")
        fi
    done
    for i in "${!workdirs[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
        procs=${STRESS_PROCS[$idx]:-1}
        [ "$procs" -lt 1 ] && procs=1
        nproc=$procs
        cpids=""
        for ((p = 0; p < nproc; p++)); do
            port=$(cat "${workdirs[$i]}/port$p")
            ccpu_i=$(cpu_slice "$ccpu" "$p" "$nproc")
            streams_i=$(streams_of_proc "$streams" "$nproc" "$p")
            [ "${streams_i:-0}" -lt 1 ] && streams_i=1
            cli=(ip netns exec "$cns" taskset -c "$ccpu_i" iperf3 -c "$sip" -B "$cip" -p "$port" -t 0 -J --connect-timeout 5000 -i "$STRESS_INTERVAL")
            cli+=(-P "$streams_i" --bidir)
            "${cli[@]}" >"${workdirs[$i]}/c${p}.json" 2>&1 &
            pid=$!
            STRESS_PIDS+=("$pid")
            cpids+="$pid "
        done
        cli_pids[$i]=$cpids
    done
    sleep 1
    for i in "${!workdirs[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        [ -n "${cli_pids[$i]}" ] || continue
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
        prev_ns[$i]=$(date +%s%N)
        prev_c[$i]=$(net_bytes "$cns" "$cif" tx_bytes || echo 0)
        prev_s[$i]=$(net_bytes "$sns" "$sif" tx_bytes || echo 0)
    done
    while [ ! -e "$COMPANION_STOP_FILE" ]; do
        any=0
        for i in "${!workdirs[@]}"; do
            [ -n "${cli_pids[$i]}" ] || continue
            if pids_alive "${cli_pids[$i]}"; then
                any=1
            else
                echo "混载打流进程提前退出"
                kill_server
                exit 1
            fi
        done
        [ "$any" -eq 1 ] || { echo "混载打流没有存活进程"; exit 1; }
        sleep 1
        local flowing=0
        for i in "${!workdirs[@]}"; do
            [ -n "${cli_pids[$i]}" ] || continue
            IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
            gbps=""
            line=$(net_take_sample "$mode" "$sns" "$sif" "$cns" "$cif" "${prev_ns[$i]}" "${prev_c[$i]}" "${prev_s[$i]}" || true)
            if [ -n "$line" ]; then
                read -r nsc cse sse gbps <<< "$line"
                prev_ns[$i]=$nsc
                prev_c[$i]=$cse
                prev_s[$i]=$sse
            fi
            if [ -n "$gbps" ] && [[ "$gbps" =~ [1-9] ]]; then
                flowing=$((flowing + 1))
            fi
        done
        if [ "$flowing" -eq "$nready" ]; then
            touch "${COMPANION_STOP_FILE}.net"
        fi
    done
    for i in "${!workdirs[@]}"; do
        [ -n "${cli_pids[$i]}" ] || continue
        for pid in ${cli_pids[$i]}; do
            kill -INT "$pid" 2>/dev/null || true
        done
    done
    for i in "${!workdirs[@]}"; do
        [ "${ready[$i]}" = "1" ] || continue
        rc=0
        for pid in ${cli_pids[$i]}; do
            wait_pid "$pid" 30 || true
        done
        if [ ! -s "${workdirs[$i]}/c0.json" ]; then
            rc=1
        fi
        IFS='|' read -r idx sns sif scpu sip cns cif ccpu cip uni bi udplen rate mtu streams <<< "${STRESS_READY[$i]}"
        min=$bi
        echo "[p${idx}-${label}-stress]"
        judge_net_stress "p${idx}-${label}-stress" "$mode" "$min" "$mtu" "$rc" "${workdirs[$i]}"
        rm -rf "${workdirs[$i]}"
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
        RESULTS+=("pair${PAIR_IDX} FAIL PCIe")
        continue
    fi
    scpu=$(pick_cpuset "$left") || { RESULTS+=("pair${PAIR_IDX} FAIL CPU"); continue; }
    avoid=$(cpu_last "$scpu")
    ccpu=$(pick_cpuset "$right" "$avoid") || { RESULTS+=("pair${PAIR_IDX} FAIL CPU"); continue; }
    sn=$(numa_of "$left")
    cn=$(numa_of "$right")
    sns="netperf_$$_${PAIR_IDX}a"
    cns="netperf_$$_${PAIR_IDX}b"
    sip="100.1.${PAIR_IDX}.1"
    cip="100.1.${PAIR_IDX}.2"
    echo "CPU ${scpu}(node ${sn}) / ${ccpu}(node ${cn})"
    echo "临时命名空间 ${sns} ${sip} / ${cns} ${cip}"
    begin_pair_setup
    if ! setup_side "$left" "$sns" "$sip"; then
        RESULTS+=("pair${PAIR_IDX} FAIL 建命名空间")
        release_pair
        continue
    fi
    sif=$SIDE_IF
    if ! setup_side "$right" "$cns" "$cip"; then
        RESULTS+=("pair${PAIR_IDX} FAIL 建命名空间")
        release_pair
        continue
    fi
    cif=$SIDE_IF
    if ! wait_lower_up "$sns" "$sif" || ! wait_lower_up "$cns" "$cif"; then
        RESULTS+=("pair${PAIR_IDX} FAIL 链路未up")
        release_pair
        continue
    fi
    smbps=$(read_mbps "$sns" "$sif") || smbps=""
    cmbps=$(read_mbps "$cns" "$cif") || cmbps=""
    echo "${sif} ${left} speed=${smbps:-?}Mb/s  ${cif} ${right} speed=${cmbps:-?}Mb/s"
    if ! [[ "$smbps" =~ ^[0-9]+$ && "$cmbps" =~ ^[0-9]+$ ]]; then
        echo "读不到数字速率"
        RESULTS+=("pair${PAIR_IDX} FAIL 速率未知")
        release_pair
        continue
    fi
    mbps=$smbps
    [ "$cmbps" -lt "$mbps" ] && mbps=$cmbps
    RATE_GBPS=$(awk -v r="$mbps" 'BEGIN{printf "%.0f", r/1000}')
    [ "$RATE_GBPS" -lt 1 ] && RATE_GBPS=1
    UNI_MIN=$(awk -v r="$mbps" 'BEGIN{printf "%.0f", r/1000*0.90}')
    BI_MIN=$(awk -v r="$mbps" 'BEGIN{printf "%.0f", r/1000*1.70}')
    SIDE_MTU=$(ns_sysfs_cat "$sns" "/sys/class/net/$sif/mtu")
    # iperf3 用带时间戳的 TCP MSS（MTU-52）判断 UDP 长度。再大就会在 JSON 前打印警告。
    UDPLEN=$((SIDE_MTU - 52))
    [ "$UDPLEN" -lt 64 ] && UDPLEN=64
    thresh="阈值:"
    if [ "$PROTO" != "udp" ]; then
        thresh="$thresh tcp单向 >= ${UNI_MIN} Gb/s   tcp双向 >= ${BI_MIN} Gb/s"
    fi
    if [ "$PROTO" != "tcp" ]; then
        thresh="$thresh udp单向 >= ${UNI_MIN} Gb/s"
    fi
    echo "$thresh"
    scpu_irq=$scpu
    ccpu_irq=$ccpu
    separate=0
    if [ "$RATE_GBPS" -ge 100 ]; then
        scpu=$(app_sibling_set "$scpu_irq")
        ccpu=$(app_sibling_set "$ccpu_irq")
        [ "$scpu" != "$scpu_irq" ] && separate=1
    fi
    na=$(cpu_count "$scpu")
    nb=$(cpu_count "$ccpu")
    [ "$nb" -lt "$na" ] && na=$nb
    PAIR_STREAMS=$(streams_for_rate "$mbps" "$na")
    PARALLEL=$PAIR_STREAMS
    PAIR_PROCS=$(procs_for "$RATE_GBPS" "$PAIR_STREAMS" "$na" "$separate")
    sdrv=$(nic_driver "$sns" "$sif")
    cdrv=$(nic_driver "$cns" "$cif")
    echo "适配: ${sif}=${sdrv} ${cif}=${cdrv}  speed=${RATE_GBPS}Gb/s  streams=${PAIR_STREAMS}"
    if [ "$PAIR_PROCS" -gt 1 ]; then
        echo "进程绑定: ${scpu} / ${ccpu}  iperf进程=${PAIR_PROCS}"
    fi
    echo "优化: tcp缓冲=4MB  backlog=250000  budget=600  slow_start_after_idle=0  测试命名空间不做连接跟踪"
    ch_want=$PAIR_STREAMS
    if [ "$PAIR_PROCS" -gt 1 ]; then
        ch_want=$(cpu_count "$scpu_irq")
    fi
    tune_if "$sns" "$sif" "$ch_want"
    echo "优化 ${sif}: ring=${TUNE_RING}  channel=${TUNE_CH}  txq=${TUNE_TXQ}  gro/gso/tso/rxhash=on"
    tune_if "$cns" "$cif" "$ch_want"
    echo "优化 ${cif}: ring=${TUNE_RING}  channel=${TUNE_CH}  txq=${TUNE_TXQ}  gro/gso/tso/rxhash=on"
    pin_nic_irqs "$left" "$scpu_irq"
    pin_nic_irqs "$right" "$ccpu_irq"
    if [ "$PAIR_PROCS" -gt 1 ]; then
        xn=$(steer_tx "$sns" "$sif" "$scpu")
        echo "XPS ${sif} -> ${scpu}  (${xn:-0})"
        xn=$(steer_tx "$cns" "$cif" "$ccpu")
        echo "XPS ${cif} -> ${ccpu}  (${xn:-0})"
    fi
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
        RESULTS+=("pair${PAIR_IDX} FAIL ping")
        release_pair
        continue
    fi
    if ! cmd_limit 15 ip netns exec "$cns" ping -c 1 -W 1 -M do -s $((SIDE_MTU - 28)) "$sip" >/dev/null; then
        if [ "$MTU_USER" -eq 0 ] && [ "$SIDE_MTU" -gt 1500 ]; then
            echo "大包 ping 失败，这对口改用 MTU 1500 再打流"
            cmd_limit 15 ip netns exec "$sns" ip link set "$sif" mtu 1500
            cmd_limit 15 ip netns exec "$cns" ip link set "$cif" mtu 1500
            SIDE_MTU=1500
            UDPLEN=$((SIDE_MTU - 52))
            [ "$UDPLEN" -lt 64 ] && UDPLEN=64
            if ! cmd_limit 15 ip netns exec "$cns" ping -c 1 -W 1 -M do -s $((SIDE_MTU - 28)) "$sip" >/dev/null; then
                echo "MTU 1500 仍不通"
                RESULTS+=("pair${PAIR_IDX} FAIL 大包")
                release_pair
                continue
            fi
        else
            echo "大包 ping 失败，当前 MTU ${SIDE_MTU} 没有贯通。可改用 --mtu 1500 或 --mtu keep"
            RESULTS+=("pair${PAIR_IDX} FAIL 大包")
            release_pair
            continue
        fi
    fi
    cif_ip=$cip
    FLOW_TAG="${left#0000:}-${sif}<->${right#0000:}-${cif}"
    NET_FLOW[$PAIR_IDX]=$FLOW_TAG
    if [ -z "${COMPANION_STOP_FILE:-}" ] && [ "$PROTO" != "udp" ]; then
        run_bw tcp-uni "$sns" "$sif" "$scpu" "$sip" "$cns" "$cif" "$ccpu" uni "$UNI_MIN"
        run_bw tcp-bi "$sns" "$sif" "$scpu" "$sip" "$cns" "$cif" "$ccpu" bi "$BI_MIN"
        run_lat tcp-lat "$sns" "$sif" "$scpu" "$sip" "$cns" "$cif" "$ccpu" tcp "$LAT_TCP_MAX"
    fi
    if [ -z "${COMPANION_STOP_FILE:-}" ] && [ "$PROTO" != "tcp" ]; then
        run_bw udp-uni "$sns" "$sif" "$scpu" "$sip" "$cns" "$cif" "$ccpu" udp "$UNI_MIN" "$UDPLEN"
        run_lat udp-lat "$sns" "$sif" "$scpu" "$sip" "$cns" "$cif" "$ccpu" udp "$LAT_UDP_MAX"
    fi
    if [ "$STRESS_SEC" -gt 0 ]; then
        STRESS_PROCS[$PAIR_IDX]=$PAIR_PROCS
        STRESS_READY+=("${PAIR_IDX}|${sns}|${sif}|${scpu}|${sip}|${cns}|${cif}|${ccpu}|${cip}|${UNI_MIN}|${BI_MIN}|${UDPLEN}|${RATE_GBPS}|${SIDE_MTU}|${PAIR_STREAMS}")
    else
        echo "网口已放回根命名空间"
        restore_moved
    fi
done

if [ "$STRESS_SEC" -gt 0 ]; then
    if [ "${#STRESS_READY[@]}" -eq 0 ]; then
        echo "没有可以压测的端口对"
        if [ -n "${COMPANION_STOP_FILE:-}" ]; then exit 1; fi
    elif [ -n "${COMPANION_STOP_FILE:-}" ]; then
        if [ "${#STRESS_READY[@]}" -ne "${#PAIR_LIST[@]}" ]; then exit 1; fi
        # 独立测试保留完整协议矩阵；混载期间持续双向 TCP，停止后再判定。
        stress_net_until_stop
        if printf '%s\n' "${RESULTS[@]}" | grep -q FAIL; then exit 1; fi
    else
        echo
        echo "===== 多端口同时压测：${#STRESS_READY[@]} 对一起打流 ====="
        if [ "$PROTO" != "udp" ]; then
            stress_net_all tcp-uni uni
            stress_net_all tcp-bi bi
        fi
        if [ "$PROTO" != "tcp" ]; then
            stress_net_all udp-uni udp
        fi
    fi
    echo "网口已放回根命名空间"
    restore_moved
fi

echo
echo "===== 汇总 ====="
if [ "${#RESULTS[@]}" -eq 0 ]; then
    echo "没有测试结果"
else
    echo "测试          参数                                          结果"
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
exit 0
