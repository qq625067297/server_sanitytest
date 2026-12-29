#!/bin/bash
set -euo pipefail

usage() {
  cat <<'EOF'
用法:
  iperf_press.sh --local-bdf <BDF1> --peer-bdf <BDF2> [--ns1 ns1] [--ns2 ns2]
               [--base-ip 192.168.200] [--prefix-len 24] [--port 5201]
               [--time 30] [--parallel 1] [--interval 1] [--reverse] [--keep-netns]

说明:
  - 两个网口在同一台 host 时，为了避免流量走 lo，会把两个网口分别放入两个 network namespace
  - 自动为两个网口配置 IPv4，并启动 iperf3 server/client 持续打流（流量经过物理网口）
  - 任意一次 iperf3 失败或网口 link down 则退出并报错
  - 支持 BDF: 0000:aa:bb.c 或 aa:bb.c
EOF
}

die() {
  echo "[ERROR] $*" >&2
  exit 1
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1"
}

# sysfs / ip / ss 卡住时按时返回。timeout 是外部命令，sudo 路径也能用。
limit() {
  local sec="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$sec" "$@"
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

as_root() {
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    "$@"
    return $?
  fi
  need_cmd sudo
  sudo -n "$@"
}

as_root_limit() {
  local sec="$1"
  shift
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    limit "$sec" "$@"
    return $?
  fi
  need_cmd sudo
  if command -v timeout >/dev/null 2>&1; then
    sudo -n timeout "$sec" "$@"
    return
  fi
  sudo -n "$@" &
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

sysfs_isdir() {
  limit 5 test -d "$1"
}

sysfs_exists() {
  limit 5 test -e "$1"
}

sysfs_cat() {
  limit 5 cat "$1"
}

sysfs_first_name() {
  limit 5 ls -1 "$1" 2>/dev/null | head -n1 || true
}

normalize_bdf() {
  local bdf="$1"
  if [[ "$bdf" =~ ^[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$ ]]; then
    echo "0000:$bdf"
    return 0
  fi
  if [[ "$bdf" =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$ ]]; then
    echo "$bdf"
    return 0
  fi
  die "BDF 格式不正确: $bdf"
}

ifname_from_bdf() {
  local bdf="$1"
  local sys="/sys/bus/pci/devices/$bdf/net"
  sysfs_isdir "$sys" || die "未找到 BDF 对应的网口: $bdf ($sys)"
  local ifname
  ifname="$(sysfs_first_name "$sys")"
  [[ -n "$ifname" ]] || die "BDF 下未发现 net 接口: $bdf"
  echo "$ifname"
}

bdf_locate_ifname() {
  local bdf="$1"
  local sys="/sys/bus/pci/devices/$bdf/net"
  if sysfs_isdir "$sys"; then
    local ifname
    ifname="$(sysfs_first_name "$sys")"
    if [[ -n "$ifname" ]]; then
      echo "root $ifname"
      return 0
    fi
  fi

  local ns
  while read -r ns; do
    [[ -n "$ns" ]] || continue
    local ifname
    ifname="$(as_root_limit 5 ip netns exec "$ns" bash -lc "ls -1 '/sys/bus/pci/devices/$bdf/net' 2>/dev/null | head -n1 || true")"
    if [[ -n "$ifname" ]]; then
      echo "$ns $ifname"
      return 0
    fi
  done < <(limit 5 ip netns list 2>/dev/null | awk '{print $1}')

  return 1
}

ensure_bdf_in_root() {
  local bdf="$1"
  local loc
  if ! loc="$(bdf_locate_ifname "$bdf")"; then
    die "BDF 下未发现 net 接口: $bdf（可能驱动未加载或网口不存在）"
  fi
  local ns ifname
  ns="$(echo "$loc" | awk '{print $1}')"
  ifname="$(echo "$loc" | awk '{print $2}')"

  if [[ "$ns" == "root" ]]; then
    echo "$ifname"
    return 0
  fi

  as_root_limit 10 ip netns exec "$ns" ip link set dev "$ifname" down >/dev/null 2>&1 || true
  as_root_limit 10 ip netns exec "$ns" ip link set dev "$ifname" netns 1

  if ! limit 5 ip link show dev "$ifname" >/dev/null 2>&1; then
    die "无法把网口迁回 root: bdf=$bdf from_ns=$ns if=$ifname"
  fi

  echo "$ifname"
}

carrier_check() {
  local ifname="$1"
  local carrier_file="/sys/class/net/$ifname/carrier"
  if sysfs_exists "$carrier_file"; then
    local c
    c="$(sysfs_cat "$carrier_file" 2>/dev/null || true)"
    [[ "$c" == "1" ]] || die "网口 link down: $ifname"
  fi
}

ip_configure() {
  local ifname="$1"
  local ip4="$2"
  local prefix_len="$3"
  as_root_limit 10 ip link set dev "$ifname" up
  as_root_limit 10 ip addr replace "$ip4/$prefix_len" dev "$ifname"
}

start_local_server() {
  local server_ip="$1"
  local port="$2"

  existing_pid="$(pgrep -f "iperf3 -s .* -p ${port}" 2>/dev/null | head -n1 || true)"
  if [[ -n "$existing_pid" ]]; then
    echo "SERVER_PID=${existing_pid}"
    return 0
  fi

  nohup iperf3 -s -B "${server_ip}" -p "${port}" >/tmp/iperf3_server_"${port}".log 2>&1 &
  server_pid=$!
  echo "SERVER_PID=${server_pid}"
}

stop_local_server() {
  local port="$1"
  pkill -f "iperf3 -s .* -p ${port}" >/dev/null 2>&1 || true
}

netns_create() {
  local ns="$1"
  if limit 5 ip netns list | awk '{print $1}' | grep -qx "$ns"; then
    return 0
  fi
  as_root_limit 10 ip netns add "$ns"
  as_root_limit 10 ip netns exec "$ns" ip link set lo up
}

netns_delete() {
  local ns="$1"
  if limit 5 ip netns list | awk '{print $1}' | grep -qx "$ns"; then
    # 删除前先尝试清理里面可能存在的进程（如 iperf3）
    as_root_limit 10 ip netns exec "$ns" pkill -f iperf3 >/dev/null 2>&1 || true
    as_root_limit 10 ip netns delete "$ns" >/dev/null 2>&1 || true
  fi
}

move_if_to_ns() {
  local ifname="$1"
  local ns="$2"
  as_root_limit 10 ip link set dev "$ifname" down
  as_root_limit 10 ip link set dev "$ifname" netns "$ns"
}

move_if_to_root() {
  local ns="$1"
  local ifname="$2"
  if limit 5 ip netns list | awk '{print $1}' | grep -qx "$ns"; then
    as_root_limit 10 ip netns exec "$ns" ip link set dev "$ifname" down
    as_root_limit 10 ip netns exec "$ns" ip link set dev "$ifname" netns 1
  fi
}

ns_ip_configure() {
  local ns="$1"
  local ifname="$2"
  local ip4="$3"
  local prefix_len="$4"
  as_root_limit 10 ip netns exec "$ns" ip link set dev "$ifname" up
  as_root_limit 10 ip netns exec "$ns" ip addr replace "$ip4/$prefix_len" dev "$ifname"
}

ns_carrier_check() {
  local ns="$1"
  local ifname="$2"
  as_root_limit 5 ip netns exec "$ns" bash -lc "c=\$(timeout 5 cat /sys/class/net/$ifname/carrier 2>/dev/null || echo 0); [[ \"\$c\" == \"1\" ]]"
}

ns_wait_carrier_up() {
  local ns="$1"
  local ifname="$2"
  local timeout_s="${3:-10}"
  local deadline=$((SECONDS + timeout_s))
  while true; do
    if as_root_limit 8 ip netns exec "$ns" bash -lc '
      if timeout 5 test -f /sys/class/net/"$1"/carrier; then
        c=$(timeout 5 cat /sys/class/net/"$1"/carrier 2>/dev/null || echo 0)
        [[ "$c" == "1" ]] && exit 0
      fi
      if timeout 5 test -f /sys/class/net/"$1"/operstate; then
        s=$(timeout 5 cat /sys/class/net/"$1"/operstate 2>/dev/null || true)
        [[ "$s" == "up" ]] && exit 0
      fi
      exit 1
    ' _ "$ifname"; then
      return 0
    fi
    if (( SECONDS >= deadline )); then
      return 1
    fi
    sleep 0.5
  done
}

start_ns_server() {
  local ns="$1"
  local server_ip="$2"
  local port="$3"
  local log_file="/tmp/iperf3_server_${port}.log"

  local existing_line
  existing_line="$(as_root_limit 5 ip netns exec "$ns" ss -lntpH "sport = :$port" 2>/dev/null | head -n1 || true)"
  if [[ -n "$existing_line" ]]; then
    local existing_pid
    existing_pid="$(echo "$existing_line" | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | head -n1)"
    echo "SERVER_PID=${existing_pid:-unknown} LOG=$log_file EXISTING=1"
    return 0
  fi

  local server_pid
  server_pid="$(as_root_limit 10 ip netns exec "$ns" bash -lc 'nohup iperf3 -s -B "$1" -p "$2" >"$3" 2>&1 & echo $!' _ "$server_ip" "$port" "$log_file")"
  [[ "$server_pid" =~ ^[0-9]+$ ]] || return 1
  echo "SERVER_PID=$server_pid LOG=$log_file EXISTING=0"
}

stop_pid() {
  local pid="$1"
  [[ -n "$pid" ]] || return 0
  [[ "$pid" =~ ^[0-9]+$ ]] || return 0
  as_root kill "$pid" >/dev/null 2>&1 || true
}

ns_listen_check() {
  local ns="$1"
  local port="$2"
  as_root_limit 5 ip netns exec "$ns" ss -lntH "sport = :$port" | grep -q ":$port"
}

wait_ns_listen() {
  local ns="$1"
  local port="$2"
  local tries="${3:-20}"
  local i
  for ((i=0; i<tries; i++)); do
    if ns_listen_check "$ns" "$port"; then
      return 0
    fi
    sleep 0.2
  done
  return 1
}

main() {
  need_cmd ip
  need_cmd ss
  need_cmd iperf3

  local local_bdf=""
  local peer_bdf=""
  local ns1="ns1"
  local ns2="ns2"
  local keep_netns="0"
  local port="5201"
  local base_ip="192.168.200"
  local prefix_len="24"
  local time_s="30"
  local parallel="1"
  local interval_s="1"
  local reverse="0"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --local-bdf) local_bdf="${2:-}"; shift 2 ;;
      --peer-bdf) peer_bdf="${2:-}"; shift 2 ;;
      --ns1) ns1="${2:-}"; shift 2 ;;
      --ns2) ns2="${2:-}"; shift 2 ;;
      --keep-netns) keep_netns="1"; shift 1 ;;
      --port) port="${2:-}"; shift 2 ;;
      --base-ip) base_ip="${2:-}"; shift 2 ;;
      --prefix-len) prefix_len="${2:-}"; shift 2 ;;
      --time) time_s="${2:-}"; shift 2 ;;
      --parallel) parallel="${2:-}"; shift 2 ;;
      --interval) interval_s="${2:-}"; shift 2 ;;
      --reverse) reverse="1"; shift 1 ;;
      -h|--help) usage; exit 0 ;;
      *) die "未知参数: $1" ;;
    esac
  done

  [[ -n "$local_bdf" ]] || die "--local-bdf 必填"
  [[ -n "$peer_bdf" ]] || die "--peer-bdf 必填"

  local_bdf="$(normalize_bdf "$local_bdf")"
  peer_bdf="$(normalize_bdf "$peer_bdf")"

  local local_ifname_root
  local peer_ifname_root
  local_ifname_root="$(ensure_bdf_in_root "$local_bdf")"
  peer_ifname_root="$(ensure_bdf_in_root "$peer_bdf")"

  [[ "$local_ifname_root" != "$peer_ifname_root" ]] || die "两个 BDF 解析到同一个网口: $local_ifname_root"

  # 执行前先清理已有的 netns，防止上次异常退出导致环境残留
  netns_delete "$ns1" >/dev/null 2>&1 || true
  netns_delete "$ns2" >/dev/null 2>&1 || true

  netns_create "$ns1"
  netns_create "$ns2"

  cleanup() {
    if [[ "${server_existing:-0}" != "1" ]]; then
      stop_pid "${server_pid:-}" >/dev/null 2>&1 || true
    fi
    move_if_to_root "$ns1" "$local_ifname_root" >/dev/null 2>&1 || true
    move_if_to_root "$ns2" "$peer_ifname_root" >/dev/null 2>&1 || true
    if [[ "$keep_netns" != "1" ]]; then
      netns_delete "$ns1" >/dev/null 2>&1 || true
      netns_delete "$ns2" >/dev/null 2>&1 || true
    fi
  }
  trap cleanup EXIT

  if limit 5 ip link show dev "$local_ifname_root" >/dev/null 2>&1; then
    move_if_to_ns "$local_ifname_root" "$ns1"
  else
    as_root_limit 5 ip netns exec "$ns1" ip link show dev "$local_ifname_root" >/dev/null 2>&1 || die "网口不在 root 或 $ns1: $local_ifname_root"
  fi

  if limit 5 ip link show dev "$peer_ifname_root" >/dev/null 2>&1; then
    move_if_to_ns "$peer_ifname_root" "$ns2"
  else
    as_root_limit 5 ip netns exec "$ns2" ip link show dev "$peer_ifname_root" >/dev/null 2>&1 || die "网口不在 root 或 $ns2: $peer_ifname_root"
  fi

  local local_ip="${base_ip}.1"
  local peer_ip="${base_ip}.2"

  ns_ip_configure "$ns1" "$local_ifname_root" "$local_ip" "$prefix_len"
  echo "[INFO] NS1=$ns1 BDF=$local_bdf IFNAME=$local_ifname_root IP=$local_ip/$prefix_len"

  ns_ip_configure "$ns2" "$peer_ifname_root" "$peer_ip" "$prefix_len"
  echo "[INFO] NS2=$ns2 BDF=$peer_bdf IFNAME=$peer_ifname_root IP=$peer_ip/$prefix_len"

  sleep 5

  if ! ns_wait_carrier_up "$ns1" "$local_ifname_root" 10; then
    as_root_limit 5 ip netns exec "$ns1" ip -d link show dev "$local_ifname_root" >/dev/null 2>&1 || true
    die "网口 link 状态未就绪(等待10s超时): ns=$ns1 if=$local_ifname_root"
  fi
  if ! ns_wait_carrier_up "$ns2" "$peer_ifname_root" 10; then
    as_root_limit 5 ip netns exec "$ns2" ip -d link show dev "$peer_ifname_root" >/dev/null 2>&1 || true
    die "网口 link 状态未就绪(等待10s超时): ns=$ns2 if=$peer_ifname_root"
  fi

  peer_info="$(start_ns_server "$ns2" "$peer_ip" "$port")" || exit 1
  echo "[INFO] SERVER: $peer_info"
  server_pid="$(echo "$peer_info" | sed -n 's/.*SERVER_PID=\([0-9]\+\).*/\1/p' | head -n1)"
  server_existing="$(echo "$peer_info" | sed -n 's/.*EXISTING=\([01]\).*/\1/p' | head -n1)"
  if ! wait_ns_listen "$ns2" "$port" 30; then
    as_root_limit 5 ip netns exec "$ns2" ss -lntp || true
    as_root_limit 5 ip netns exec "$ns2" bash -lc "tail -n 80 /tmp/iperf3_server_${port}.log 2>/dev/null || true" >&2 || true
    die "iperf3 server 未监听端口: ns=$ns2 ip=$peer_ip port=$port"
  fi

  while true; do
    if ! ns_carrier_check "$ns1" "$local_ifname_root"; then
      die "网口 link down: $local_ifname_root"
    fi
    if ! ns_carrier_check "$ns2" "$peer_ifname_root"; then
      die "网口 link down: $peer_ifname_root"
    fi
    local args=( -c "$peer_ip" -p "$port" -B "$local_ip" -t "$time_s" -P "$parallel" --connect-timeout 5000 )
    if [[ "$reverse" == "1" ]]; then
      args+=( -R )
    fi
    # iperf3 -t 到期后仍可能卡在驱动里，外层再留一段收尾时间。
    local iperf_limit=$((time_s + 20))
    if as_root_limit "$iperf_limit" ip netns exec "$ns1" iperf3 "${args[@]}"; then
      :
    else
      rc=$?
      die "iperf3 打流失败(rc=$rc): peer_ip=$peer_ip port=$port local_bdf=$local_bdf if=$local_ifname_root ip=$local_ip"
    fi
    sleep "$interval_s"
  done
}

main "$@"
