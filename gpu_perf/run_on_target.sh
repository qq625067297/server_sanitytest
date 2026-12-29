#!/bin/bash
# 兼容旧用法：同步到被测机并执行。推荐改用工程入口：
#   python3 sanitytest.py gpu_perf_main HOST USER PASS [--quick ...]
set -u

TARGET="${1:-}"
if [[ -z "$TARGET" ]]; then
  echo "usage: $0 <gpu-host-ip> [run_gpu_perf.sh args...]" >&2
  echo "prefer: python3 ../sanitytest.py gpu_perf_main <host> root <pass> ..." >&2
  exit 2
fi
shift

ROOT="$(cd "$(dirname "$0")" && pwd)"
PASS="${TARGET_PASS:-1}"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o PreferredAuthentications=password -o PubkeyAuthentication=no -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4)
REMOTE="/home/gpu_perf"

timeout 60 sshpass -p "$PASS" ssh "${SSH_OPTS[@]}" "root@${TARGET}" "mkdir -p ${REMOTE}" || exit 1
timeout "${GPU_PERF_UPLOAD_TIMEOUT_SEC:-600}" sshpass -p "$PASS" scp "${SSH_OPTS[@]}" \
  "$ROOT/run_gpu_perf.py" \
  "$ROOT/perf_parse.py" \
  "$ROOT/tool_discovery.py" \
  "$ROOT/gpu_log.py" \
  "$ROOT/run_gpu_perf.sh" \
  "$ROOT/enflame.py" \
  "$ROOT/platform_info.py" \
  "$ROOT/tools.json" \
  "$ROOT/tools_enflame.json" \
  "root@${TARGET}:${REMOTE}/" || exit 1

quoted=""
if [[ $# -gt 0 ]]; then
  quoted=$(printf '%q ' "$@")
fi

PIDFILE="${REMOTE}/logs/suite.pid"
set +e
timeout "${GPU_PERF_TIMEOUT_SEC:-14400}" sshpass -p "$PASS" ssh "${SSH_OPTS[@]}" "root@${TARGET}" \
  "mkdir -p ${REMOTE}/logs && rm -f ${PIDFILE} && setsid bash -lc 'cd ${REMOTE} && chmod +x run_gpu_perf.sh && GPU_PERF_LOG_DIR=${REMOTE}/logs python3 -u run_gpu_perf.py ${quoted}' & echo \$! > ${PIDFILE}; wait \$!"
rc=$?
set -e
if [[ "$rc" -eq 124 ]]; then
  timeout 30 sshpass -p "$PASS" ssh "${SSH_OPTS[@]}" "root@${TARGET}" \
    "pid=\$(cat ${PIDFILE} 2>/dev/null || true); if [ -n \"\$pid\" ]; then kill -TERM -\"\$pid\" 2>/dev/null || kill -TERM \"\$pid\" 2>/dev/null || true; sleep 2; kill -KILL -\"\$pid\" 2>/dev/null || kill -KILL \"\$pid\" 2>/dev/null || true; fi" \
    >/dev/null 2>&1 || true
fi
exit "$rc"
