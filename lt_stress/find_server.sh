#!/usr/bin/env bash
#
# 发现待测机 → 上传 stress 包 → 远端执行 main.sh → 回收结果
# 依赖：sshpass（密码 SSH，不使用 expect）
#
# 用法：
#   ./find_server.sh --prefix 192.168.1 --start 101 --end 120
#   ./find_server.sh --ips 192.168.1.101,192.168.1.102
#

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

ROOT_USER="root"
ROOT_PASS="1"

IP_PREFIX=""
IP_START=""
IP_END=""
IP_LIST=""

CONNECT_TIMEOUT_SEC=8
TRANSFER_TIMEOUT_SEC=3600
SCAN_INTERVAL_SEC=10
TOTAL_TIMEOUT_SEC=3600
HOST_TIMEOUT_SEC=14400
NO_NEW_HOST_GRACE_SEC=300
MAX_PARALLEL=25

REMOTE_BASE_DIR="/tmp/lt_loop_mix_stress"
LOCAL_OUT_DIR="${SCRIPT_DIR}/results"

SCP_RETRY_MAX=3
SCP_RETRY_SLEEP_MIN=2
SCP_RETRY_SLEEP_MAX=15

PAYLOAD_TAR=""
PAYLOAD_BYTES=0
SSH_OPTS=()

init_ssh_opts() {
  SSH_OPTS=(
    -o StrictHostKeyChecking=no
    -o UserKnownHostsFile=/dev/null
    -o ConnectTimeout="${CONNECT_TIMEOUT_SEC}"
    -o PreferredAuthentications=password
    -o PubkeyAuthentication=no
    -o LogLevel=ERROR
    -o ServerAliveInterval=15
    -o ServerAliveCountMax=4
    -o TCPKeepAlive=yes
  )
}

usage() {
  cat <<'EOF'
用法：
  ./find_server.sh --prefix 192.168.1 --start 101 --end 120
  ./find_server.sh --ips 192.168.1.101,192.168.1.102

依赖：sshpass、ssh、scp、tar

流程：扫描可 SSH 的待测机 → 上传 stress 包并启动 main.sh → 等待结束 → 拉取结果 tar。

可选参数：
  --out-dir DIR            本地保存目录（默认：./results）
  --parallel N             并发测试数（默认：25）
  --total-timeout SEC      最大扫描发现时间（默认：3600）
  --host-timeout SEC       单机测试最大等待（默认：14400）
  --grace SEC              无新机器出现后停止扫描的宽限（默认：300）
  --scan-interval SEC      扫描间隔（默认：10）
  --connect-timeout SEC    SSH 建连超时（默认：8）
  --transfer-timeout SEC   保留参数（兼容，当前由 SSH KeepAlive 保障长传）
  --remote-base DIR        远端工作目录前缀（默认：/tmp/lt_loop_mix_stress）
  --scp-retry N            SCP/SSH 重试次数（默认：3）
  --user USER              SSH 用户（默认：root）
  --pass PASS              SSH 密码（默认：1）
EOF
}

die() { echo "[ERROR] $*" >&2; exit 1; }
log() { echo "[$(date '+%F %T')] $*"; }
have_cmd() { command -v "$1" >/dev/null 2>&1; }

SSH_CMD_TIMEOUT_SEC="${SSH_CMD_TIMEOUT_SEC:-120}"

ssh_run() {
  local ip="$1"; shift
  timeout "${SSH_CMD_TIMEOUT_SEC}" sshpass -p "${ROOT_PASS}" ssh "${SSH_OPTS[@]}" "${ROOT_USER}@${ip}" -- bash -lc "$*"
}

ssh_run_xfer() {
  local ip="$1"; shift
  timeout "${TRANSFER_TIMEOUT_SEC:-3600}" sshpass -p "${ROOT_PASS}" ssh "${SSH_OPTS[@]}" "${ROOT_USER}@${ip}" -- bash -lc "$*"
}

ssh_probe() {
  local ip="$1"
  timeout "${CONNECT_TIMEOUT_SEC:-8}" sshpass -p "${ROOT_PASS}" ssh "${SSH_OPTS[@]}" "${ROOT_USER}@${ip}" -- true >/dev/null 2>&1
}

scp_to() {
  local ip="$1" src="$2" dst="$3"
  timeout "${TRANSFER_TIMEOUT_SEC:-600}" sshpass -p "${ROOT_PASS}" scp "${SSH_OPTS[@]}" -p -q -- "${src}" "${ROOT_USER}@${ip}:${dst}"
}

scp_from() {
  local ip="$1" src="$2" dst="$3"
  timeout "${TRANSFER_TIMEOUT_SEC:-600}" sshpass -p "${ROOT_PASS}" scp "${SSH_OPTS[@]}" -p -q -- "${ROOT_USER}@${ip}:${src}" "${dst}"
}

_retry_sleep() {
  local attempt="$1"
  local sleep_sec=$(( SCP_RETRY_SLEEP_MIN * attempt ))
  (( sleep_sec > SCP_RETRY_SLEEP_MAX )) && sleep_sec="${SCP_RETRY_SLEEP_MAX}"
  sleep "${sleep_sec}"
}

_verify_tar_sane() {
  local f="$1" sz
  [[ -f "${f}" ]] || return 1
  sz="$(stat -c %s "${f}" 2>/dev/null || echo 0)"
  (( sz > 100 )) || return 1
  tar -tzf "${f}" >/dev/null 2>&1
}

scp_to_retry() {
  local ip="$1" src="$2" dst="$3" what="${4:-文件}"
  local attempt=0 rc=0
  while (( attempt < SCP_RETRY_MAX )); do
    attempt=$(( attempt + 1 ))
    set +e; scp_to "${ip}" "${src}" "${dst}"; rc=$?; set -e
    (( rc == 0 )) && return 0
    log "  [${ip}] 上传${what} 第${attempt}/${SCP_RETRY_MAX}次失败 (rc=${rc})"
    (( attempt < SCP_RETRY_MAX )) && _retry_sleep "${attempt}"
  done
  return "${rc}"
}

scp_from_retry() {
  local ip="$1" src="$2" dst="$3" what="${4:-文件}"
  local attempt=0 rc=0
  while (( attempt < SCP_RETRY_MAX )); do
    attempt=$(( attempt + 1 ))
    set +e; scp_from "${ip}" "${src}" "${dst}"; rc=$?; set -e
    if (( rc == 0 )); then
      if _verify_tar_sane "${dst}"; then
        return 0
      fi
      log "  [${ip}] 下载的${what}校验失败，重试"
      rm -f "${dst}"
    else
      log "  [${ip}] 下载${what} 第${attempt}/${SCP_RETRY_MAX}次失败 (rc=${rc})"
    fi
    (( attempt < SCP_RETRY_MAX )) && _retry_sleep "${attempt}"
  done
  return "${rc}"
}

ssh_run_retry() {
  local ip="$1"; shift
  local attempt=0 rc=0
  while (( attempt < SCP_RETRY_MAX )); do
    attempt=$(( attempt + 1 ))
    set +e; ssh_run "${ip}" "$*"; rc=$?; set -e
    (( rc == 0 )) && return 0
    if (( attempt < SCP_RETRY_MAX )); then
      log "  [${ip}] ssh rc=${rc}，第${attempt}/${SCP_RETRY_MAX}次重试"
      _retry_sleep "${attempt}"
    fi
  done
  return "${rc}"
}

# scp 失败时用 ssh cat 兜底
_download_result_fallback() {
  local ip="$1" remote_tar="$2" local_dst="$3"
  log "  [${ip}] 兜底：ssh cat 拉取..."
  set +e
  ssh_run_xfer "${ip}" "cat '${remote_tar}'" > "${local_dst}.piped" 2>/dev/null
  local rc=$?
  set -e
  if (( rc == 0 )) && _verify_tar_sane "${local_dst}.piped"; then
    mv "${local_dst}.piped" "${local_dst}"
    log "  [${ip}] 管道下载成功"
    return 0
  fi
  rm -f "${local_dst}.piped"
  log "  [${ip}] 兜底下载失败"
  return 1
}

get_sn() {
  local ip="$1" out=""
  set +e
  out="$(ssh_run "${ip}" "dmidecode -s system-serial-number 2>/dev/null | head -n1" 2>/dev/null)"
  set -e
  out="$(printf '%s' "${out}" | tr -d '\r\n' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  if [[ -z "${out}" || "${out}" == "Not Specified" || "${out}" == "None" || "${out}" == "To be filled by O.E.M." ]]; then
    echo "UNKNOWN_SN"
  else
    echo "${out}" | tr '/:\\ ' '____'
  fi
}

build_payload_tar() {
  [[ -n "${PAYLOAD_TAR}" && -s "${PAYLOAD_TAR}" ]] && return 0
  [[ -f "${SCRIPT_DIR}/main.sh" ]] || die "缺少 main.sh: ${SCRIPT_DIR}/main.sh"

  PAYLOAD_TAR="$(mktemp /tmp/.find_srv_payload_XXXXXX.tar.gz)"
  log "打包 stress 源（全场一次，多机复用）..."
  local tar_rc=0
  (
    cd "${SCRIPT_DIR}"
    tar \
      --exclude='./results' --exclude='./results_*' \
      --exclude='./pcie_lt_logs' --exclude='./logs' --exclude='./logs_*' \
      --exclude='./lt_loop_test/logs' --exclude='./lt_loop_test/pcie_lt_logs' \
      --exclude='./mixed_stress/logs' \
      --exclude='./__pycache__' --exclude='*/__pycache__' --exclude='*.pyc' \
      --exclude='./.git' --exclude='*.swp' --exclude='*~' --exclude='.DS_Store' \
      --exclude='./changelist' --exclude='./配置说明' --exclude='./find_server.sh' \
      --transform="s,^\./,," \
      -czf "${PAYLOAD_TAR}" . 2>/dev/null
  ) || tar_rc=$?

  if (( tar_rc != 0 )) || [[ ! -s "${PAYLOAD_TAR}" ]]; then
    rm -f "${PAYLOAD_TAR}"; PAYLOAD_TAR=""
    die "打包 stress 目录失败 (rc=${tar_rc})"
  fi
  PAYLOAD_BYTES="$(stat -c %s "${PAYLOAD_TAR}" 2>/dev/null || echo 0)"
  log "打包完成: ${PAYLOAD_TAR} (${PAYLOAD_BYTES} bytes)"
}

_host_fail() {
  local host_dir="$1" code="$2" reason="$3"
  echo "${code}" > "${host_dir}/main.exitcode"
  printf '%s\n' "${reason}" > "${host_dir}/.fail_reason"
  log "[$(basename "${host_dir}")] 失败: ${reason} (exit=${code})"
  return "${code}"
}

_pack_and_fetch() {
  local ip="$1" remote_dir="$2" remote_tar="$3" remote_exitcode="$4" remote_log="$5" host_dir="$6" tag="${7:-result}"

  set +e
  ssh_run_xfer "${ip}" "cd '${remote_dir}' && tar --ignore-failed-read -czf '${remote_tar}' main.sh main.exitcode run.log lt_loop_test/logs lt_loop_test/pcie_lt_logs mixed_stress/logs 2>/dev/null || tar -czf '${remote_tar}' main.exitcode run.log 2>/dev/null || tar -czf '${remote_tar}' main.exitcode 2>/dev/null || true" \
    > "${host_dir}/.remote_pack_info.txt" 2>&1
  set -e

  local local_tar="${host_dir}/${tag}_${ip}.tar.gz"
  log "[${ip}] 拉取结果 tar → ${local_tar}"
  if ! scp_from_retry "${ip}" "${remote_tar}" "${local_tar}" "结果 tar"; then
    _download_result_fallback "${ip}" "${remote_tar}" "${local_tar}" || true
  else
    log "[${ip}] 结果 tar 拉取成功"
  fi

  if ! _verify_tar_sane "${local_tar}"; then
    log "[${ip}] tar 校验失败，回退抓取 exitcode/日志尾"
    set +e
    ssh_run "${ip}" "cat '${remote_exitcode}' 2>/dev/null" > "${host_dir}/main.exitcode"
    ssh_run "${ip}" "tail -c 200000 '${remote_log}' 2>/dev/null" > "${host_dir}/run.tail.log" 2>/dev/null
    set -e
    return 1
  fi

  if [[ ! -f "${host_dir}/main.exitcode" ]]; then
    tar -xzf "${local_tar}" -O --wildcards --no-anchored 'main.exitcode' 2>/dev/null \
      | tr -d '\r\n ' > "${host_dir}/main.exitcode" || true
  fi
  return 0
}

remote_prepare_and_run() {
  local ip="$1" ts="$2" host_dir="$3"
  local remote_dir="${REMOTE_BASE_DIR}/${ts}"
  local remote_main="${remote_dir}/main.sh"
  local remote_payload="${remote_dir}/.find_srv_payload.tar.gz"
  local remote_log="${remote_dir}/run.log"
  local remote_exitcode="${remote_dir}/main.exitcode"
  local remote_tar="${remote_dir}/result_${ip}.tar.gz"

  [[ -n "${PAYLOAD_TAR}" && -s "${PAYLOAD_TAR}" ]] || {
    _host_fail "${host_dir}" 126 "本地 payload 缺失"; return 126
  }

  log "[${ip}] 准备远端目录：${remote_dir}"
  set +e; ssh_run_retry "${ip}" "mkdir -p '${remote_dir}' && chmod 755 '${remote_dir}'"; local rc_mk=$?; set -e
  if (( rc_mk != 0 )); then
    _host_fail "${host_dir}" 126 "无法创建远端目录"; return 126
  fi

  log "[${ip}] 上传 stress 源 (${PAYLOAD_BYTES} bytes)..."
  if ! scp_to_retry "${ip}" "${PAYLOAD_TAR}" "${remote_payload}" "stress 源 tar"; then
    _host_fail "${host_dir}" 126 "stress源上传失败"; return 126
  fi

  log "[${ip}] 远端解压..."
  set +e
  ssh_run "${ip}" "
    set -euo pipefail
    cd '${remote_dir}'
    tar -xzf '.find_srv_payload.tar.gz'
    rm -f '.find_srv_payload.tar.gz'
    chmod +x main.sh mixed_stress/gpu_mixed_stress_auto.py lt_loop_test/pcie_lt_test.py \
      mixed_stress/iperf_press.sh lt_loop_test/iperf_press.sh 2>/dev/null || true
    test -f main.sh
  " > "${host_dir}/.unpack_info.txt" 2>&1
  local rc_unpack=$?
  set -e
  if (( rc_unpack != 0 )); then
    cat "${host_dir}/.unpack_info.txt" >&2 || true
    _host_fail "${host_dir}" 126 "stress源解压失败"; return 126
  fi

  if ! ssh_run "${ip}" "test -f '${remote_main}'" >/dev/null 2>&1; then
    _host_fail "${host_dir}" 126 "main.sh缺失"; return 126
  fi

  log "[${ip}] 启动远端测试（后台）..."
  set +e
  ssh_run "${ip}" "
    set -euo pipefail
    cd '${remote_dir}'
    rm -f '${remote_exitcode}'
    nohup bash -c 'bash ./main.sh >./run.log 2>&1; ec=\$?; printf \"%s\\n\" \"\$ec\" > ./main.exitcode' >/dev/null 2>&1 &
    BKPID=\$!
    echo \${BKPID} > '${remote_dir}/.pid'
    disown \${BKPID} 2>/dev/null || true
    echo spawned=\${BKPID}
  " > "${host_dir}/.spawn.txt" 2>&1
  local rc_spawn=$?
  set -e
  if (( rc_spawn != 0 )); then
    cat "${host_dir}/.spawn.txt" >&2 || true
    _host_fail "${host_dir}" "${rc_spawn}" "启动远端命令失败"; return "${rc_spawn}"
  fi
  log "[${ip}] 启动成功: $(tr -d '\r\n' < "${host_dir}/.spawn.txt" 2>/dev/null || echo '?')"

  local wait_max="${HOST_TIMEOUT_SEC}" waited=0
  while (( waited < wait_max )); do
    set +e
    local still
    still="$(ssh_run "${ip}" "if [ -f '${remote_exitcode}' ]; then echo DONE; else echo RUNNING; fi" 2>/dev/null | tr -d '\r\n')"
    set -e
    if [[ "${still}" == "DONE" ]]; then
      log "[${ip}] 远端进程退出，打包并拉取结果..."
      # 远端退出不等于测试通过。拉取失败或 main.exitcode 非 0 都不能回报成功。
      if ! _pack_and_fetch "${ip}" "${remote_dir}" "${remote_tar}" "${remote_exitcode}" "${remote_log}" "${host_dir}" "result"; then
        log "[${ip}] 结果拉取失败"
        return 1
      fi
      local host_rc=""
      if [[ -f "${host_dir}/main.exitcode" ]]; then
        host_rc="$(tr -d '\r\n ' < "${host_dir}/main.exitcode" || true)"
      fi
      if [[ ! "${host_rc}" =~ ^[0-9]+$ ]]; then
        _host_fail "${host_dir}" 1 "缺少有效 main.exitcode"
        return 1
      fi
      if (( host_rc != 0 )); then
        log "[${ip}] 远端测试失败 rc=${host_rc}"
        return "${host_rc}"
      fi
      log "[${ip}] 完成"
      return 0
    fi
    sleep "${SCAN_INTERVAL_SEC}"
    waited=$(( waited + SCAN_INTERVAL_SEC ))
    if (( waited % 300 == 0 )); then
      log "[${ip}] 仍在运行... 已等待 ${waited}s / ${wait_max}s"
    fi
  done

  log "[${ip}] 等待远端结束超时 (${wait_max}s)，停止当次远端负载后打包日志"
  # 本地等待结束不能把 DUT 上的 main.sh 留着继续跑。
  set +e
  ssh_run "${ip}" "
    pid=\$(cat '${remote_dir}/.pid' 2>/dev/null || true)
    kill_tree() {
      local p=\"\$1\" sig=\"\$2\" c
      [ -n \"\$p\" ] || return 0
      for c in \$(pgrep -P \"\$p\" 2>/dev/null || true); do
        kill_tree \"\$c\" \"\$sig\"
      done
      kill -\"\$sig\" \"\$p\" 2>/dev/null || true
    }
    if [ -n \"\$pid\" ]; then
      kill_tree \"\$pid\" TERM
      sleep 2
      kill_tree \"\$pid\" KILL
    fi
  " >/dev/null 2>&1
  set -e
  _pack_and_fetch "${ip}" "${remote_dir}" "${remote_tar}" "${remote_exitcode}" "${remote_log}" "${host_dir}" "result_timeout" || true
  echo "124" > "${host_dir}/main.exitcode"
  printf '远端测试超时\n' > "${host_dir}/.fail_reason"
  return 124
}

run_one_host() {
  local ip="$1" ts="$2" out_root="$3" sn="${4:-}"
  [[ -z "${sn}" ]] && sn="$(get_sn "${ip}" || true)"
  [[ -z "${sn}" ]] && sn="UNKNOWN_SN"

  local host_dir="${out_root}/${sn}_${ip}"
  mkdir -p "${host_dir}"
  printf 'sn=%s\nip=%s\nts=%s\n' "${sn}" "${ip}" "${ts}" > "${host_dir}/host.meta"

  log "[${ip}] SN=${sn}  输出: ${host_dir}"
  set +e; remote_prepare_and_run "${ip}" "${ts}" "${host_dir}"; local rc=$?; set -e
  [[ -f "${host_dir}/main.exitcode" ]] || echo "${rc}" > "${host_dir}/main.exitcode"
  log "[${ip}] done rc=${rc}"
  return "${rc}"
}

parse_args() {
  while (( $# > 0 )); do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      --prefix) IP_PREFIX="${2:-}"; shift 2 ;;
      --start) IP_START="${2:-}"; shift 2 ;;
      --end) IP_END="${2:-}"; shift 2 ;;
      --ips) IP_LIST="${2:-}"; shift 2 ;;
      --out-dir) LOCAL_OUT_DIR="${2:-}"; shift 2 ;;
      --parallel) MAX_PARALLEL="${2:-}"; shift 2 ;;
      --total-timeout) TOTAL_TIMEOUT_SEC="${2:-}"; shift 2 ;;
      --host-timeout) HOST_TIMEOUT_SEC="${2:-}"; shift 2 ;;
      --grace) NO_NEW_HOST_GRACE_SEC="${2:-}"; shift 2 ;;
      --scan-interval) SCAN_INTERVAL_SEC="${2:-}"; shift 2 ;;
      --connect-timeout) CONNECT_TIMEOUT_SEC="${2:-}"; shift 2 ;;
      --transfer-timeout) TRANSFER_TIMEOUT_SEC="${2:-}"; shift 2 ;;
      --remote-base) REMOTE_BASE_DIR="${2:-}"; shift 2 ;;
      --scp-retry) SCP_RETRY_MAX="${2:-}"; shift 2 ;;
      --user) ROOT_USER="${2:-}"; shift 2 ;;
      --pass) ROOT_PASS="${2:-}"; shift 2 ;;
      --cmd-timeout) shift 2 ;; # 兼容旧参数，已无 expect 可忽略
      *) die "未知参数：$1" ;;
    esac
  done

  [[ "${MAX_PARALLEL}" =~ ^[0-9]+$ ]] && (( MAX_PARALLEL >= 1 )) || die "--parallel 必须是正整数"
  [[ "${SCP_RETRY_MAX}" =~ ^[0-9]+$ ]] && (( SCP_RETRY_MAX >= 1 )) || die "--scp-retry 必须是正整数"

  if [[ -n "${IP_LIST}" ]]; then return 0; fi
  [[ -n "${IP_PREFIX}" ]] || die "缺少 --prefix 或 --ips"
  [[ -n "${IP_START}" ]] || die "缺少 --start 或 --ips"
  [[ -n "${IP_END}" ]] || die "缺少 --end 或 --ips"
  (( IP_START <= IP_END )) || die "--start 不能大于 --end"
}

build_ip_list() {
  if [[ -n "${IP_LIST}" ]]; then
    local OLD_IFS="${IFS}" ip
    local -a ips=()
    IFS=','; ips=(${IP_LIST}); IFS="${OLD_IFS}"
    for ip in "${ips[@]}"; do
      ip="$(echo "${ip}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
      [[ -n "${ip}" ]] && printf '%s\n' "${ip}"
    done
    return 0
  fi
  local i
  for ((i=IP_START; i<=IP_END; i++)); do
    printf '%s\n' "${IP_PREFIX}.${i}"
  done
}

_cleanup_payload() {
  [[ -n "${PAYLOAD_TAR}" && -f "${PAYLOAD_TAR}" ]] && rm -f "${PAYLOAD_TAR}" || true
}

write_summary() {
  local out_root="$1" summary="${out_root}/summary.csv"
  {
    echo "sn,ip,result_tar,exit_code,fail_reason"
    local d host_path meta_sn meta_ip tar_path exit_code reason
    while IFS= read -r d; do
      host_path="${out_root}/${d}"
      meta_sn=""; meta_ip=""
      if [[ -f "${host_path}/host.meta" ]]; then
        meta_sn="$(awk -F= '/^sn=/{print substr($0,4); exit}' "${host_path}/host.meta")"
        meta_ip="$(awk -F= '/^ip=/{print substr($0,4); exit}' "${host_path}/host.meta")"
      fi
      [[ -z "${meta_ip}" ]] && meta_ip="${d##*_}" && meta_sn="${d%_*}"
      tar_path="$(find "${host_path}" -maxdepth 1 -type f \( -name 'result_*.tar.gz' -o -name 'result_timeout_*.tar.gz' \) -printf '%f\n' 2>/dev/null | head -n 1)"
      exit_code=""
      if [[ -f "${host_path}/main.exitcode" ]]; then
        exit_code="$(tr -d '\r\n ' < "${host_path}/main.exitcode" || true)"
      elif [[ -n "${tar_path}" ]]; then
        exit_code="$(tar -xzf "${host_path}/${tar_path}" -O --wildcards --no-anchored 'main.exitcode' 2>/dev/null | tr -d '\r\n ' || true)"
      fi
      reason=""
      [[ -f "${host_path}/.fail_reason" ]] && reason="$(tr '\n' ' ' < "${host_path}/.fail_reason" | sed 's/,/;/g')"
      echo "${meta_sn},${meta_ip},${tar_path},${exit_code},${reason}"
    done < <(find "${out_root}" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort)
  } > "${summary}"
  log "汇总：${summary}"
}

main() {
  parse_args "$@"
  have_cmd sshpass || die "缺少 sshpass，请先安装（仅支持 sshpass 密码登录）"
  have_cmd ssh && have_cmd scp && have_cmd tar || die "缺少 ssh/scp/tar"
  init_ssh_opts
  trap _cleanup_payload EXIT

  local ts out_root ips_file ip_total
  ts="$(date '+%Y%m%d%H%M%S')"
  out_root="${LOCAL_OUT_DIR}/${ts}"
  mkdir -p "${out_root}"

  ips_file="${out_root}/.ip_list.txt"
  build_ip_list | sort -u > "${ips_file}"
  ip_total="$(wc -l < "${ips_file}" | tr -d ' ')"

  build_payload_tar

  log "输出目录：${out_root}"
  log "扫描范围：${ip_total} 个 IP  并发：${MAX_PARALLEL}"
  log "超时：scan=${TOTAL_TIMEOUT_SEC}s host=${HOST_TIMEOUT_SEC}s grace=${NO_NEW_HOST_GRACE_SEC}s connect=${CONNECT_TIMEOUT_SEC}s"

  local start_epoch last_new_epoch now_epoch launched=0
  start_epoch="$(date +%s)"
  last_new_epoch="${start_epoch}"
  declare -A seen_ip=() seen_sn=()

  while true; do
    now_epoch="$(date +%s)"
    (( now_epoch - start_epoch >= TOTAL_TIMEOUT_SEC )) && { log "达到最大扫描等待时间，停止发现"; break; }
    (( now_epoch - last_new_epoch >= NO_NEW_HOST_GRACE_SEC )) && { log "已 ${NO_NEW_HOST_GRACE_SEC}s 无新机器，停止发现"; break; }
    (( ${#seen_ip[@]} >= ip_total )) && { log "扫描范围内 IP 均已处理 (launched=${launched})，停止发现"; break; }

    while (( $(jobs -rp | wc -l) >= MAX_PARALLEL )); do
      wait -n || true
    done

    while IFS= read -r ip; do
      [[ -n "${ip}" ]] || continue
      [[ -n "${seen_ip["${ip}"]+x}" ]] && continue
      ssh_probe "${ip}" || continue

      local sn
      sn="$(get_sn "${ip}" || true)"
      [[ -z "${sn}" ]] && sn="UNKNOWN_SN"

      if [[ "${sn}" != "UNKNOWN_SN" && -n "${seen_sn["${sn}"]+x}" ]]; then
        log "[${ip}] SN=${sn} 已在测，跳过重复 IP"
        seen_ip["${ip}"]=1
        continue
      fi

      seen_ip["${ip}"]=1
      [[ "${sn}" != "UNKNOWN_SN" ]] && seen_sn["${sn}"]=1
      last_new_epoch="$(date +%s)"
      launched=$(( launched + 1 ))
      log "发现待测机 [${launched}] ${ip} SN=${sn}"
      run_one_host "${ip}" "${ts}" "${out_root}" "${sn}" &
    done < "${ips_file}"

    sleep "${SCAN_INTERVAL_SEC}"
  done

  log "等待 ${launched} 台机器任务结束..."
  wait || true
  write_summary "${out_root}"
  local fail=0 host_name host_path host_rc
  while IFS= read -r host_name; do
    [[ -n "${host_name}" ]] || continue
    host_path="${out_root}/${host_name}"
    host_rc=""
    if [[ -f "${host_path}/main.exitcode" ]]; then
      host_rc="$(tr -d '\r\n ' < "${host_path}/main.exitcode" || true)"
    fi
    if [[ ! "${host_rc}" =~ ^[0-9]+$ ]] || (( host_rc != 0 )); then
      fail=1
    fi
  done < <(find "${out_root}" -mindepth 1 -maxdepth 1 -type d -printf '%f\n')
  if (( fail != 0 )); then
    log "有机器测试失败，结果目录：${out_root}"
    return 1
  fi
  log "完成。已启动 ${launched} 台，结果目录：${out_root}"
}

main "$@"
