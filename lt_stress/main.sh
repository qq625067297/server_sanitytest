#!/usr/bin/env bash

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

LT_LOOP_DIR="${SCRIPT_DIR}/lt_loop_test"
MIXED_STRESS_DIR="${SCRIPT_DIR}/mixed_stress"

# 配置文件已更名，避免与 diagnostics 的 CWD config.json 冲突；
# kill 场景通过 extends 继承基配置路径，无需再配两套工具路径。
LT_LOOP_CMD=(python3 pcie_lt_test.py --config lt_loop_config.json --auto-devices --min-auto-dsp 1)
MIXED_STRESS_CMD=(python3 gpu_mixed_stress_auto.py --config mixed_stress_config.json --gpu-count 6 --no-burn)
MIXED_STRESS_WITH_KILL_CMD=(python3 gpu_mixed_stress_auto.py --config mixed_stress_config_kill.json --gpu-count 6 --no-burn)

UID_CMD=(ipmitool raw 0x3c 0x36 0x00 0xE5 0xAA 0x04)
QICK_BLINK='0x04'
SLOW_BLINK='0x01'
OFF_UID='0x00'
SOLID_UID='0xff'

STEP_PID=""
STEP_PGID=""
LAST_EXIT_CODE=0

set_uid_status() {
    local uid_status="${1:-}"
    case "${uid_status}" in
    "PASS") "${UID_CMD[@]}" "${SOLID_UID}" || true ;;
    "FAIL") "${UID_CMD[@]}" "${QICK_BLINK}" || true ;;
    "TEST") "${UID_CMD[@]}" "${SLOW_BLINK}" || true ;;
    "OFF")  "${UID_CMD[@]}" "${OFF_UID}"  || true ;;
    *) return 0 ;;
    esac
    return 0
}

_kill_tree_recursive() {
    local pid="${1:-}"
    local sig="${2:-TERM}"
    [[ -n "${pid}" && "${pid}" =~ ^[0-9]+$ ]] || return 0
    kill -0 "${pid}" >/dev/null 2>&1 || return 0
    local children
    children="$(pgrep -P "${pid}" 2>/dev/null || true)"
    if [[ -n "${children}" ]]; then
        local child
        while IFS= read -r child; do
            [[ -n "${child}" ]] || continue
            _kill_tree_recursive "${child}" "${sig}"
        done <<< "${children}"
    fi
    kill -s "${sig}" "${pid}" >/dev/null 2>&1 || true
}

stop_step() {
    local sig="${1:-TERM}"
    local pid_list="${STEP_PID:-}"

    if [[ -z "${pid_list}" ]]; then
        pid_list="$(pgrep -f "pcie_lt_test.py|gpu_mixed_stress_auto.py" 2>/dev/null || true)"
    fi

    [[ -n "${pid_list}" ]] || return 0

    local pid
    while IFS= read -r pid; do
        [[ -n "${pid}" ]] || continue
        [[ "${pid}" =~ ^[0-9]+$ ]] || continue
        kill -0 "${pid}" >/dev/null 2>&1 || continue
        _kill_tree_recursive "${pid}" "${sig}"
    done <<< "${pid_list}"

    local i
    for i in 1 2 3 4 5 6 7 8 9 10; do
        local any_alive=0
        while IFS= read -r pid; do
            [[ -n "${pid}" ]] || continue
            [[ "${pid}" =~ ^[0-9]+$ ]] || continue
            if kill -0 "${pid}" >/dev/null 2>&1; then
                any_alive=1
                break
            fi
        done <<< "${pid_list}"
        [[ "${any_alive}" == "1" ]] || break
        sleep 0.2
    done

    while IFS= read -r pid; do
        [[ -n "${pid}" ]] || continue
        [[ "${pid}" =~ ^[0-9]+$ ]] || continue
        if kill -0 "${pid}" >/dev/null 2>&1; then
            _kill_tree_recursive "${pid}" "KILL"
        fi
    done <<< "${pid_list}"

    return 0
}

run_step() {
    local name="${1:?run_step: name is required}"
    local workdir="${2:?run_step: workdir is required}"
    shift 2

    if [[ ! -d "${workdir}" ]]; then
        echo "[ERROR] workdir not found: ${workdir}" >&2
        return 2
    fi

    local original_dir
    original_dir="$(pwd)"
    cd "${workdir}"

    STEP_PID=""
    STEP_PGID=""

    local use_setsid_w=0
    if command -v setsid >/dev/null 2>&1; then
        if timeout 5 setsid --help 2>&1 2>/dev/null | grep -q -- "-w" 2>/dev/null; then
            use_setsid_w=1
        fi
    fi

    local rc=0
    set +e
    if [[ "${use_setsid_w}" == "1" ]]; then
        setsid -w -- "$@" &
        STEP_PID=$!
        STEP_PGID="${STEP_PID}"
    else
        (
            if command -v setpgrp >/dev/null 2>&1; then
                exec setpgrp -- "$@"
            else
                exec "$@"
            fi
        ) &
        STEP_PID=$!
        STEP_PGID="${STEP_PID}"
    fi

    local step_timeout="${STEP_TIMEOUT_S:-604800}"
    local waited=0
    while kill -0 "${STEP_PID}" >/dev/null 2>&1; do
        if [[ "${waited}" -ge "${step_timeout}" ]]; then
            echo "[ERROR] ${name} timed out after ${step_timeout}s" >&2
            stop_step "TERM"
            wait "${STEP_PID}" 2>/dev/null || true
            cd "${original_dir}"
            return 124
        fi
        sleep 1
        waited=$((waited + 1))
    done
    wait "${STEP_PID}"
    rc=$?
    set -e

    cd "${original_dir}"

    if [[ "${rc}" == "0" ]]; then
        echo "${name} test ------------------------------------ [Passed]"
        STEP_PID=""
        STEP_PGID=""
        return 0
    fi
    echo "${name} test ------------------------------------ [Failed] (exit=${rc})"
    stop_step "TERM"
    STEP_PID=""
    STEP_PGID=""
    return "${rc}"
}

_on_unexpected_error() {
    local rc=$?
    LAST_EXIT_CODE="${rc}"
    echo "[ERROR] Unexpected error, exit code ${rc}" >&2
    callers="$(caller 0 2>/dev/null || true)"
    [[ -n "${callers}" ]] && echo "  at: ${callers}" >&2
    stop_step "TERM" || true
    exit "${rc}"
}

on_exit() {
    local rc="${LAST_EXIT_CODE}"
    # find_server.sh 等调度器通过该文件判断远端测试是否结束
    printf '%s\n' "${rc}" > "${SCRIPT_DIR}/main.exitcode" 2>/dev/null || true
    if [[ "${rc}" == "0" ]]; then
        set_uid_status PASS
    else
        set_uid_status FAIL
    fi
    stop_step "TERM" || true
    return 0
}

trap on_exit EXIT
trap _on_unexpected_error ERR
trap 'LAST_EXIT_CODE=130; stop_step INT || true; exit 130' INT
trap 'LAST_EXIT_CODE=143; stop_step TERM || true; exit 143' TERM

echo "Start testing... (script_dir=${SCRIPT_DIR})"
echo "  LT_LOOP_DIR   = ${LT_LOOP_DIR}"
echo "  MIXED_DIR     = ${MIXED_STRESS_DIR}"
set_uid_status TEST

run_step "lt_loop" "${LT_LOOP_DIR}" "${LT_LOOP_CMD[@]}" || {
    rc=$?
    LAST_EXIT_CODE="${rc}"
    exit "${rc}"
}
run_step "mixed_stress" "${MIXED_STRESS_DIR}" "${MIXED_STRESS_CMD[@]}" || {
    rc=$?
    LAST_EXIT_CODE="${rc}"
    exit "${rc}"
}
run_step "mixed_stress_with_kill" "${MIXED_STRESS_DIR}" "${MIXED_STRESS_WITH_KILL_CMD[@]}" || {
    rc=$?
    LAST_EXIT_CODE="${rc}"
    exit "${rc}"
}

LAST_EXIT_CODE=0
exit 0
