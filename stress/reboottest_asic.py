#!/usr/bin/env python3
import os
import sys

_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from stress.reboottest import (
    ERROR_INFO_KEYS, MODE_TO_TAG, STOP_FAILURE_STAGES, STOP_FAILURE_CODES,
    CONTINUE_OK_CODES,
    STAGE_RESULT_KEYS, DEFAULT_SERIAL_COMMAND, DEFAULT_SERIAL_TIMEOUT,
    SERIAL_REMOTE_TIMEOUT_BUFFER,
    SWITCHINFO_VENDOR, SWITCHINFO_RETRY_TIMES,
    SWITCHINFO_DEVSTA_INDEX, SWITCHINFO_CE_INDEX, SWITCHINFO_UE_INDEX,
    START_BANNER, ITERATION_BANNER, RESULT_BANNER, SUMMARY_BANNER,
    FINAL_SUMMARY_BANNER, BANNER_END,
    IterationFailure,
    result_success, result_failure, classify_remote_rc,
    normalize_iteration_result, result_from_exception,
    build_iteration_event, build_run_summary, build_report_payload,
    write_run_report, get_iteration_tag, finalize_iteration,
    build_failure_info, should_stop_after_failure,
    summarize_failure_events, log_failure_event_summary,
    log_final_run_summary,
    callcmd, remote_capture_output, remotecmd_retry,
    ipmi_cmd, clear_bmc_sel, classify_ipmi_error, normalize_power_status,
    ipmi_cmd_retry, check_power_status, ensure_power_status,
    run_dc_cycle, run_ac_cycle, pdu_switch_retry, perform_power_action,
    get_remote_boot_id, waitforos,
    parse_single_serial_command, parse_serial_commands, serial_check,
    log_mode_host, log_error_occurrence_summary,
    get_log_dir_path, get_error_summary_path, load_error_summary, save_error_summary,
    fetch_remote_error_info, check_remote_dmesg_aer,
    DMESG_COMPLTO_PATTERNS, DMESG_AER_UNRECOVERABLE_PATTERNS,
    build_iteration_error_summary, log_json_data,
    run_remote_check_step,
    setup_logger,
    log_iteration_start, log_iteration_end,
    check_error_logs, check_serial_logs,
    log_error_message_summary,
    run_iterations,
    collect_iteration_post_checks, collect_failure_artifacts,
    do_iteration, run_mode_iterations,
    run_switchinfo_check, collect_switchinfo_baseline,
    prepare_host_support_files, initialize_host,
    apply_runtime_settings,
    parse_pdu_ports, resolve_crosslink_arg, validate_mode_inputs,
    finalize_run, execute_reboottest, execute_mode_run,
    reboottest_main, main,
)


if __name__ == "__main__":
    main()
