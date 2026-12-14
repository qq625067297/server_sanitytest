#!/bin/bash
# 网卡性能测试入口。第一个参数选择模式，其余参数原样交给对应脚本。
#
# 用法:
#   perf_test.sh ib
#   perf_test.sh ib --bdf 06:00.0 --duration 10 --mps keep --stress 60
#   perf_test.sh net
#   perf_test.sh net --proto tcp --bdf 16:00.0,16:00.1 --mtu 9000 --parallel 8 --stress 60
#   perf_test.sh --mode ib --bdf 06:00.0
#   perf_test.sh --mode net --stress 60
#
# ib   InfiniBand 带宽和时延，所有端口对同一项并行。
# net  以太网带宽和时延，功能测试逐对，压测同时打。
set -u

HERE=$(cd "$(dirname "$0")" && pwd)

usage() {
    sed -n '2,13p' "$0"
    exit 2
}

if [ $# -lt 1 ]; then
    usage
fi

MODE=""
case "$1" in
    ib|net)
        MODE=$1
        shift
        ;;
    --mode)
        if [ $# -lt 2 ]; then
            usage
        fi
        MODE=$2
        shift 2
        ;;
    -h|--help)
        usage
        ;;
    *)
        echo "未知模式: $1"
        usage
        ;;
esac

case "$MODE" in
    ib) target="$HERE/ib_perf_test.sh" ;;
    net) target="$HERE/net_perf_test.sh" ;;
    *)
        echo "模式只能是 ib 或 net"
        usage
        ;;
esac

if [ ! -f "$target" ]; then
    echo "找不到 $target"
    exit 1
fi

if [ $# -gt 0 ]; then
    exec /bin/bash "$target" "$@"
else
    exec /bin/bash "$target"
fi
